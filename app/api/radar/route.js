import { ensureLoop, getRadar, getRadarState } from "@/lib/cache.js";

export const dynamic = "force-dynamic";
export const runtime = "nodejs";

export async function GET() {
  ensureLoop();
  try {
    const state = await getRadar();
    return Response.json(state, {
      headers: { "Cache-Control": "no-store" },
    });
  } catch (err) {
    const state = getRadarState();
    return Response.json(
      {
        ...state,
        data: state.data,
        error: err?.message || state.error || "计算失败",
        computing: false,
        progress: state.data ? state.progress : "计算失败",
      },
      { status: state.data ? 200 : 500, headers: { "Cache-Control": "no-store" } },
    );
  }
}
