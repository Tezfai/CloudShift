import type { Metadata } from "next";
import "@fontsource-variable/geist";
import "./styles.css";

export const metadata: Metadata = {
  title: "CloudShift · Experiment review",
  description:
    "Review measured Kubernetes workload changes and the evidence behind each decision.",
  robots: { index: false, follow: false },
};

export default function Layout({
  children,
}: Readonly<{ children: React.ReactNode }>) {
  return (
    <html lang="en">
      <body>{children}</body>
    </html>
  );
}
