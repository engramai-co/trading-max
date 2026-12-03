import { NextResponse, type NextRequest } from "next/server";
import {
  evaluateWebRequest,
  webEntryRejectionResponse,
} from "./lib/web-entry";

export function proxy(request: NextRequest): Response {
  const decision = evaluateWebRequest(request);
  if (!decision.allowed) {
    return webEntryRejectionResponse(decision, request.method);
  }

  return NextResponse.next();
}
