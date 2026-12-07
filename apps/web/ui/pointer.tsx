"use client";

import { useBreakpoint } from "@/lib/hooks";
import { createContext, useContext, type ReactNode } from "react";

const FinePointer = createContext(false);

export function FinePointerProvider({ children }: { children: ReactNode }) {
  const fine = useBreakpoint("finePointer");
  return <FinePointer.Provider value={fine}>{children}</FinePointer.Provider>;
}

export function useFinePointer() {
  return useContext(FinePointer);
}
