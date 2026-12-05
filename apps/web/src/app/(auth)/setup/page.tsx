"use client";

import { useRouter } from "next/navigation";
import { type FormEvent, useEffect, useState } from "react";
import { Loader2 } from "lucide-react";

import AuthShell from "@/components/auth/auth-shell";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { api, ApiError } from "@/lib/api";
import { useAuth } from "@/lib/auth";
import { useFirstRunSetup } from "@/lib/first-run-setup";

const OWNER_COMMAND = "make owner EMAIL=you@example.org";

export default function SetupPage() {
  const { status, signIn } = useAuth();
  const setup = useFirstRunSetup();
  const router = useRouter();
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    if (status === "signed-in") router.replace("/");
    else if (setup.data && !setup.data.required) router.replace("/login");
  }, [status, setup.data, router]);

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const data = new FormData(event.currentTarget);
    const name = String(data.get("name") ?? "").trim();
    const email = String(data.get("email") ?? "").trim();
    const password = String(data.get("password") ?? "");
    const orgName = String(data.get("org_name") ?? "").trim();
    if (!name || !email || !password) return;

    setPending(true);
    setError("");
    try {
      const result = await api.completeFirstRunSetup({
        name,
        email,
        password,
        org_name: orgName,
      });
      await signIn(result.token);
      router.replace("/");
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        router.replace("/login");
        return;
      }
      setError(err instanceof Error ? err.message : "Setup did not complete. Please try again.");
      setPending(false);
    }
  }

  if (setup.isPending || (setup.data && !setup.data.required)) {
    return (
      <AuthShell>
        <p className="flex items-center gap-2 text-[0.9375rem] text-muted-foreground" role="status">
          <Loader2 className="size-4 animate-spin" />
          Checking this workspace…
        </p>
      </AuthShell>
    );
  }

  if (setup.isError || !setup.data?.available) {
    return (
      <AuthShell>
        <div className="rise rise-1">
          <h1 className="font-display text-4xl text-foreground">No account yet</h1>
          <p className="mt-2 text-[0.9375rem] text-muted-foreground">
            {setup.isError
              ? "The workspace could not be reached. Check that it is running and reload."
              : "This workspace is published on the network, so its first owner is created on the server."}
          </p>
        </div>
        {setup.isError ? null : (
          <div className="rise rise-2 mt-8 space-y-3">
            <pre className="overflow-x-auto rounded-xl border border-border bg-muted/40 px-4 py-3 font-mono text-[0.8125rem] text-foreground">
              {OWNER_COMMAND}
            </pre>
            <p className="text-[0.875rem] text-muted-foreground">Then sign in with that account.</p>
          </div>
        )}
      </AuthShell>
    );
  }

  return (
    <AuthShell>
      <div className="rise rise-1">
        <h1 className="font-display text-4xl text-foreground">Set up your workspace</h1>
        <p className="mt-2 text-[0.9375rem] text-muted-foreground">
          Create the account you will sign in with.
        </p>
      </div>

      <form method="post" onSubmit={handleSubmit} className="rise rise-2 mt-8 space-y-4" noValidate>
        <div className="space-y-2">
          <Label htmlFor="name">Your name</Label>
          <Input
            id="name"
            name="name"
            autoComplete="given-name"
            autoFocus
            required
            maxLength={80}
            className="h-11 rounded-xl"
          />
        </div>
        <div className="space-y-2">
          <Label htmlFor="email">Email</Label>
          <Input
            id="email"
            name="email"
            type="email"
            autoComplete="email"
            placeholder="you@university.edu"
            required
            maxLength={320}
            className="h-11 rounded-xl"
          />
        </div>
        <div className="space-y-2">
          <Label htmlFor="password">Password</Label>
          <Input
            id="password"
            name="password"
            type="password"
            autoComplete="new-password"
            required
            minLength={12}
            maxLength={200}
            aria-describedby="password-hint"
            className="h-11 rounded-xl"
          />
          <p id="password-hint" className="text-[0.75rem] text-muted-foreground">
            At least 12 characters mixing letters, digits or symbols, or a 16-character passphrase.
          </p>
        </div>
        <div className="space-y-2">
          <Label htmlFor="org_name">Workspace name</Label>
          <Input
            id="org_name"
            name="org_name"
            autoComplete="organization"
            placeholder="My Lab"
            maxLength={200}
            className="h-11 rounded-xl"
          />
        </div>

        <div aria-live="polite" role="status">
          {error ? (
            <p className="font-mono text-[0.75rem] tracking-wide text-destructive">{error}</p>
          ) : null}
        </div>

        <Button type="submit" disabled={pending} className="h-11 w-full rounded-full text-[0.9375rem]">
          {pending ? (
            <>
              <Loader2 className="size-4 animate-spin" />
              Creating workspace…
            </>
          ) : (
            "Create workspace"
          )}
        </Button>
      </form>
    </AuthShell>
  );
}
