import { expect, it } from "vitest";
import { GET } from "./route";

it.each([
  ["", "/review?account=A"],
  ["?reviewView=attribution", "/review?reviewView=attribution&account=A"],
  ["?account=B&reviewView=decisions&decision=x&tag=a&tag=b", "/review?account=B&decision=x&tag=a&tag=b"],
])("permanently redirects earlier review links %s", (suffix, target) => {
  const response = GET(new Request("http://localhost/account-analysis" + suffix));
  expect(response.status).toBe(308);
  expect(response.headers.get("Location")).toBe(target);
});
