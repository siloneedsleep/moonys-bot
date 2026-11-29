import { redirect } from "next/navigation";
import { Dashboard } from "../components/dashboard";
import { currentUser } from "../lib/dashboard-auth";

export const dynamic = "force-dynamic";
export default async function Home() {
  const user = await currentUser();
  if (!user) redirect("/login");
  return <Dashboard section="overview" username={user.username} role={user.role} />;
}
