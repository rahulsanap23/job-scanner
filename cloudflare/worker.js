// Relay for public careers APIs that refuse GitHub's shared runner IPs (429): Workday, iCIMS job search and Microsoft's
// careers search (LinkedIn also answers 429 to Cloudflare, so it is not relayed). The Worker sends the request from Cloudflare's network instead. Free plan: 100,000 requests/day, no server to keep running.
//
//   POST https://<worker>/?u=<url-encoded Workday URL>      header X-Proxy-Key: <PROXY_KEY>
//
// Only the addresses below are relayed, and only with the key.
const ALLOWED = [
  /^https:\/\/[a-z0-9-]+\.wd\d+\.myworkdayjobs\.com\/(wday\/cxs\/|[^?]*\/job\/)/i,
  /^https:\/\/apply\.careers\.microsoft\.com\/api\/pcsx\//i,
  /^https:\/\/[a-z0-9-]+\.icims\.com\/jobs\/search\?/i,
];
const UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/129.0 Safari/537.36";

export default {
  async fetch(request, env) {
    if (!env.PROXY_KEY || request.headers.get("X-Proxy-Key") !== env.PROXY_KEY) {
      return new Response("forbidden", { status: 403 });
    }
    const target = new URL(request.url).searchParams.get("u") || "";
    if (!ALLOWED.some((re) => re.test(target))) return new Response("target not allowed", { status: 400 });
    if (!["GET", "POST"].includes(request.method)) return new Response("method not allowed", { status: 405 });

    const headers = {
      "User-Agent": UA,
      "Accept": request.headers.get("Accept") || "application/json",
      "Accept-Language": "en-US,en;q=0.9",
    };
    const ct = request.headers.get("Content-Type");
    if (ct) headers["Content-Type"] = ct;

    const upstream = await fetch(target, {
      method: request.method,
      headers,
      body: request.method === "POST" ? await request.text() : undefined,
    });
    // pass status (429 included), body and type straight back; tell the caller where it came from
    const out = new Response(upstream.body, { status: upstream.status });
    out.headers.set("Content-Type", upstream.headers.get("Content-Type") || "application/json");
    const ra = upstream.headers.get("Retry-After");
    if (ra) out.headers.set("Retry-After", ra);
    out.headers.set("X-Relayed-By", "cloudflare-worker");
    return out;
  },
};
