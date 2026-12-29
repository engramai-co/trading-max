import { afterEach, expect, it, vi } from "vitest";
import { GET } from "@/app/api/backend/dashboard/lens/[view]/route";

vi.mock("server-only", () => ({}));
const { backendFetch } = vi.hoisted(() => ({backendFetch:vi.fn()}));
vi.mock("@/lib/backend", () => ({backendFetch, backendUrl:() => "http://127.0.0.1:8421"}));
afterEach(() => vi.clearAllMocks());

it("forwards a retained publication to the API", async () => {
  const request = new Request("http://localhost/api/backend/dashboard/lens/analytics?scope=isa&range=ALL&detail=summary&runId=original");
  backendFetch.mockResolvedValue(Response.json({runId:"original"}));
  const response = await GET(request, {params:Promise.resolve({view:"analytics"})});
  expect(response.status).toBe(200);
  const upstream = new URL(backendFetch.mock.calls[0][0], "http://localhost");
  expect(upstream.pathname).toBe("/v1/dashboard/lens/analytics");
  expect(Object.fromEntries(upstream.searchParams)).toEqual({run_id:"original",scope:"isa",range:"ALL",detail:"summary"});
});

it.each([["2", "v2"], [undefined, "v1"]])("respects the requested holdings format %s", async (version, expected) => {
  const request = new Request("http://localhost/api/backend/dashboard/lens/holdings-positions?runId=original&detail=summary", {
    headers: version ? { "X-Trading-Max-Lens": version } : {},
  });
  backendFetch.mockResolvedValue(Response.json({ runId: "original" }));
  await GET(request, { params: Promise.resolve({ view: "holdings-positions" }) });
  expect(backendFetch.mock.calls[0][0]).toBe(`/${expected}/dashboard/lens/holdings-positions?detail=summary&run_id=original`);
});
