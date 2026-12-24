import { redirect } from "next/navigation";
import { getMe } from "@/lib/api";

export default async function OnboardingLayout({
  children,
}: {
  children: React.ReactNode;
}) {
  const me = await getMe();
  if (!me) redirect("/login");
  // Onboarding asks once. After consent is granted, turning AI off or
  // back on lives in Settings (/settings#ai-consent), which is where the
  // consent page tells people to go.
  if (me.phi_consent_granted) redirect("/dashboard");
  return <>{children}</>;
}
