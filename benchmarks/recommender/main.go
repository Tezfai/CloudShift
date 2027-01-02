// Feed one independent time series to upstream VPA. No Kubernetes client or credentials.
package main

import (
	"encoding/json"
	"fmt"
	"os"
	"time"

	autoscaling "k8s.io/api/autoscaling/v1"
	core "k8s.io/api/core/v1"
	meta "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/labels"
	vpa "k8s.io/autoscaler/vertical-pod-autoscaler/pkg/apis/autoscaling.k8s.io/v1"
	"k8s.io/autoscaler/vertical-pod-autoscaler/pkg/recommender/config"
	"k8s.io/autoscaler/vertical-pod-autoscaler/pkg/recommender/logic"
	"k8s.io/autoscaler/vertical-pod-autoscaler/pkg/recommender/model"
)

type observation struct {
	ID                     string
	Digest                 string
	Start                  time.Time
	CPUMillis, MemoryBytes int64
	CPU, Memory, Offsets   []int64
}

type sample struct {
	ID         string            `json:"id"`
	Digest     string            `json:"observation_sha256"`
	Namespace  string            `json:"namespace"`
	APIVersion string            `json:"target_api_version"`
	Kind       string            `json:"target_kind"`
	Name       string            `json:"target_name"`
	Mode       vpa.UpdateMode    `json:"update_mode"`
	Container  string            `json:"container_name"`
	Provided   bool              `json:"recommendation_provided"`
	Target     core.ResourceList `json:"target"`
}

func check(err error) {
	if err != nil {
		panic("invalid recommender input")
	}
}

func recommend(o observation) sample {
	if len(o.Offsets) != 24 || len(o.Memory) != 24 || len(o.CPU) != 23 || o.Start.IsZero() || o.CPUMillis <= 0 || o.MemoryBytes <= 0 {
		panic("incomplete two-minute series")
	}
	c := config.DefaultRecommenderConfig()
	engine := logic.CreatePodResourceRecommender(logic.RecommendationConfig{
		SafetyMarginFraction: c.SafetyMarginFraction,
		PodMinCPUMillicores:  c.PodMinCPUMillicores, PodMinMemoryMb: c.PodMinMemoryMb,
		TargetCPUPercentile: c.TargetCPUPercentile, LowerBoundCPUPercentile: c.LowerBoundCPUPercentile,
		UpperBoundCPUPercentile: c.UpperBoundCPUPercentile, ConfidenceIntervalCPU: c.ConfidenceIntervalCPU,
		TargetMemoryPercentile: c.TargetMemoryPercentile, LowerBoundMemoryPercentile: c.LowerBoundMemoryPercentile,
		UpperBoundMemoryPercentile: c.UpperBoundMemoryPercentile, ConfidenceIntervalMemory: c.ConfidenceIntervalMemory,
	})
	mode := vpa.UpdateModeOff
	obj := &vpa.VerticalPodAutoscaler{
		TypeMeta:   meta.TypeMeta{APIVersion: "autoscaling.k8s.io/v1", Kind: "VerticalPodAutoscaler"},
		ObjectMeta: meta.ObjectMeta{Name: "invoice", Namespace: "finops-bench", CreationTimestamp: meta.NewTime(o.Start)},
		Spec: vpa.VerticalPodAutoscalerSpec{
			TargetRef:    &autoscaling.CrossVersionObjectReference{APIVersion: "apps/v1", Kind: "Deployment", Name: "invoice"},
			UpdatePolicy: &vpa.PodUpdatePolicy{UpdateMode: &mode},
		},
	}
	cluster := model.NewClusterState(c.CheckpointsGCInterval)
	selector := labels.Set{"app": "invoice"}
	check(cluster.AddOrUpdateVpa(obj, selector.AsSelector()))
	pod := model.PodID{Namespace: obj.Namespace, PodName: "invoice"}
	id := model.ContainerID{PodID: pod, ContainerName: "invoice"}
	cluster.AddOrUpdatePod(pod, selector, core.PodRunning)
	check(cluster.AddOrUpdateContainer(id, model.Resources{
		model.ResourceCPU: model.ResourceAmount(o.CPUMillis), model.ResourceMemory: model.ResourceAmount(o.MemoryBytes),
	}))
	for i, offset := range o.Offsets {
		if offset != int64(2000+5000*i) {
			panic("invalid sample time")
		}
		add := func(resource model.ResourceName, value int64) {
			check(cluster.AddSample(&model.ContainerUsageSampleWithKey{Container: id,
				ContainerUsageSample: model.ContainerUsageSample{Resource: resource, Usage: model.ResourceAmount(value),
					MeasureStart: o.Start.Add(time.Duration(offset) * time.Millisecond)}}))
		}
		add(model.ResourceMemory, o.Memory[i])
		if i < len(o.CPU) {
			add(model.ResourceCPU, o.CPU[i])
		}
	}
	state := cluster.VPAs()[model.VpaID{Namespace: obj.Namespace, VpaName: obj.Name}]
	if state == nil || state.UpdateMode == nil || *state.UpdateMode != vpa.UpdateModeOff || len(cluster.GetMatchingPods(state)) != 1 {
		panic("missing Off-mode workload")
	}
	targets := engine.GetRecommendedPodResources(state.AggregateStateByContainerName())
	state.UpdateRecommendation(logic.MapToListOfRecommendedContainerResources(targets, logic.RecommendationFormat{
		HumanizeMemory: c.HumanizeMemory, RoundCPUMillicores: c.RoundCPUMillicores, RoundMemoryBytes: c.RoundMemoryBytes,
	}))
	state.UpdateConditions(true)
	status := state.AsStatus()
	ref := state.TargetRef
	out := sample{ID: o.ID, Digest: o.Digest, Namespace: obj.Namespace, APIVersion: ref.APIVersion, Kind: ref.Kind,
		Name: ref.Name, Mode: *state.UpdateMode, Container: id.ContainerName, Provided: state.ConditionActive(vpa.RecommendationProvided)}
	if out.Provided {
		if status.Recommendation == nil || len(status.Recommendation.ContainerRecommendations) != 1 {
			panic("ambiguous recommendation")
		}
		r := status.Recommendation.ContainerRecommendations[0]
		if r.ContainerName != id.ContainerName {
			panic("wrong container")
		}
		out.Target = r.Target
	}
	return out
}

func main() {
	var batch []observation
	decoder := json.NewDecoder(os.Stdin)
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&batch); err != nil || len(batch) != 40 {
		fmt.Fprintln(os.Stderr, "expected 40 development windows")
		os.Exit(1)
	}
	results := make([]sample, len(batch))
	for i, o := range batch {
		results[i] = recommend(o)
	}
	check(json.NewEncoder(os.Stdout).Encode(results))
}
