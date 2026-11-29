"use client";

export default function ErrorPage({ reset }: { error: Error & { digest?: string }; reset: () => void }) {
  return <main className="login-wrap"><section className="card login"><div className="brandmark">✦</div><h1>Không thể tải trang</h1><p className="muted">Kết nối có thể đang gián đoạn. Vui lòng thử lại sau ít phút.</p><button className="primary compact" onClick={reset}>Thử lại</button></section></main>;
}
