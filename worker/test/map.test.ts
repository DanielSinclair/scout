import { afterEach, expect, it, vi } from "vitest";
import { mapPage, viewerBox, viewerPoint } from "../src/map";
import { call, setup } from "./helpers";

afterEach(() => vi.restoreAllMocks());

it("selects a configured box without exposing or caching viewer coordinates", async () => {
  const cf = {latitude:"39.321234",longitude:"-120.321234",regionCode:"CA"};
  expect(viewerBox(cf)).toEqual([-121.2,38.4,-119.6,39.9]);
  expect(viewerBox({regionCode:"AK"})).toEqual([-136.5,59.1,-135,59.8]);
  expect(viewerBox({region:"Alaska"})).toEqual(viewerBox({regionCode:"AK"}));
  expect(viewerBox()).toBeNull();
  const page = mapPage({cf} as unknown as Request);
  const body = await page.text();
  expect(body).toContain("viewer = [-121.2,38.4,-119.6,39.9]");
  expect(body).not.toContain(cf.latitude);
  expect(body).not.toContain(cf.longitude);
  expect(body).toContain("pacific-northwest");
  expect(page.headers.get("Cache-Control")).toContain("no-store");
});

it("injects only a rounded (0.1°) viewer point for the first map view", async () => {
  expect(viewerPoint({latitude:"38.356789",longitude:"-121.987654"})).toEqual({lat:38.4,lon:-122});
  expect(viewerPoint({})).toBeNull();
  expect(viewerPoint({latitude:"95",longitude:"1"})).toBeNull();
  const body = await mapPage({cf:{latitude:"38.356789",longitude:"-121.987654"}} as unknown as Request).text();
  expect(body).toContain('where = {"lat":38.4,"lon":-122}');
  expect(body).not.toContain("38.356789");
});

it("redirects old public URLs without origin traffic or losing the variant", async () => {
  const {env,origin} = setup();
  for (const [old,canonical] of [
    ["/r/pacific_northwest","/r/pacific-northwest"],
    ["/og/sierra_tahoe.jpg","/og/sierra-tahoe.jpg"],
    ["/map?region=sierra_tahoe&car=1","/map?region=sierra-tahoe&car=1"],
    ["/f/20261227/CA_ab_022600.jpg?w=320","/f/20261227/CA--ab-022600.jpg?w=320"],
    ["/cam/CA_ab/latest.jpg","/cam/CA--ab/latest.jpg"],
    ["/api/chain_controls","/api/chain-controls"],
  ]) {
    const r = await call(env,old);
    expect(r.status).toBe(301);
    expect(r.headers.get("Location")).toBe("https://scout.test"+canonical);
  }
  expect(origin.calls).toHaveLength(0);
});
