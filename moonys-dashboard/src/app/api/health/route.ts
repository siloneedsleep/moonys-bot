import { NextResponse } from "next/server";
import { pingDatabase } from "../../../lib/mongodb";

export async function GET() {
  try { return NextResponse.json(await pingDatabase()); }
  catch { return NextResponse.json({ ok: false }, { status: 503 }); }
}
