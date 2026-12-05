"use client";

import { useQuery } from "@tanstack/react-query";

import { api } from "@/lib/api";

/** Reads whether this deployment still needs its first account. */
export function useFirstRunSetup() {
  return useQuery({
    queryKey: ["first-run-setup"],
    queryFn: () => api.firstRunSetupStatus(),
    staleTime: 0,
    gcTime: 0,
    retry: false,
    refetchOnWindowFocus: "always",
  });
}
