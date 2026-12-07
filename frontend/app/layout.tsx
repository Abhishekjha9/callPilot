import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = {
  title: "CallPilot AI",
  description: "Speak with Alex, Vertexx Studio’s AI assistant.",
};

export default function Layout({ children }: Readonly<{ children: React.ReactNode }>) {
  return <html lang="en"><body>{children}</body></html>;
}
