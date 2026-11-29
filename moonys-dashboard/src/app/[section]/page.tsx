import { notFound, redirect } from "next/navigation";
import { Dashboard, type Section } from "../../components/dashboard";
import { currentUser } from "../../lib/dashboard-auth";

export const dynamic = "force-dynamic";
export default async function SectionPage({ params }: { params: Promise<{ section: string }> }) {
  const { section } = await params;
  if (!["security", "config", "economy", "community", "automation", "settings"].includes(section)) notFound();
  const user = await currentUser();
  if (!user) redirect("/login");
  return <Dashboard section={section as Section} username={user.username} role={user.role} />;
}
