import type { Metadata } from "next";
import "./style.css";

export const metadata: Metadata = { title: "Moonys • Quản trị", description: "Bảng điều khiển Moonys" };
export default function Layout({ children }: Readonly<{ children: React.ReactNode }>) {
  return <html lang="vi"><body>{children}</body></html>;
}
