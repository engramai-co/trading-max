import { test, type APIRequestContext } from "@playwright/test";
import { evaluateLocalWorkstationGate } from "./local-workstation-mode";

export function requireLocalWorkstation(request: APIRequestContext): Promise<void> {
  return evaluateLocalWorkstationGate(request, (condition, reason) => {
    test.skip(condition, reason);
  });
}
