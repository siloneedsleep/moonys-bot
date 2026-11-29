"use client";
import { useState, type FormEvent } from "react";
import { useRouter } from "next/navigation";

export function ChangePassword() {
  const router = useRouter();
  const [message, setMessage] = useState("");
  const [busy, setBusy] = useState(false);
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault(); setBusy(true); setMessage("");
    const form = new FormData(event.currentTarget);
    try {
      const response = await fetch("/moonys/api/auth/change-password", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ currentPassword: form.get("currentPassword"), newPassword: form.get("newPassword") }) });
      const data = await response.json();
      if (!response.ok) { setMessage(data.error || "Không thể đổi mật khẩu."); return; }
      router.push("/login"); router.refresh();
    } catch { setMessage("Không thể kết nối. Hãy thử lại."); }
    finally { setBusy(false); }
  }
  return <section className="card servers"><h2>Đổi mật khẩu</h2><p className="muted">Sau khi đổi, bạn cần đăng nhập lại.</p><form className="form" onSubmit={submit}><label>Mật khẩu hiện tại<input name="currentPassword" type="password" autoComplete="current-password" required /></label><label>Mật khẩu mới<input name="newPassword" type="password" autoComplete="new-password" minLength={12} maxLength={256} required /></label>{message && <p className="error" role="alert">{message}</p>}<button className="primary" disabled={busy}>{busy ? "Đang lưu…" : "Đổi mật khẩu"}</button></form></section>;
}
