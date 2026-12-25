export async function register() {
  if (process.env.NEXT_RUNTIME === "nodejs") {
    const { ensureLoop } = await import("./lib/cache.js");
    ensureLoop();
  }
}
