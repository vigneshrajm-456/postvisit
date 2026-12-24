/**
 * Real sign-in against Supabase Auth (email + password).
 *
 * Calls the GoTrue password grant endpoint directly with fetch, so no extra
 * package is needed. Returns the signed access token that the backend verifies
 * with SUPABASE_JWT_SECRET (api/auth.py).
 *
 * The role is read from app_metadata.role, which only the service-role key can
 * set (scripts/seed_demo.py). The backend reads the same field, so the two agree.
 *
 * Limitation: the access token is not refreshed. When it expires (1 hour by
 * default) the backend answers 401 and the user signs in again.
 */

import type { UserRole } from "@/types";

const SUPABASE_URL = process.env.NEXT_PUBLIC_SUPABASE_URL || "";
const SUPABASE_ANON_KEY = process.env.NEXT_PUBLIC_SUPABASE_ANON_KEY || "";

/** True when real sign-in is configured. Without it the login page uses the sandbox. */
export const isSupabaseAuthConfigured = Boolean(SUPABASE_URL && SUPABASE_ANON_KEY);

export interface SupabaseSession {
  accessToken: string;
  userId: string;
  role: UserRole;
  name: string;
  expiresAt: number | null;
}

export async function signInWithPassword(email: string, password: string): Promise<SupabaseSession> {
  if (!isSupabaseAuthConfigured) {
    throw new Error("Sign-in is not configured (NEXT_PUBLIC_SUPABASE_URL / NEXT_PUBLIC_SUPABASE_ANON_KEY).");
  }

  const res = await fetch(`${SUPABASE_URL.replace(/\/$/, "")}/auth/v1/token?grant_type=password`, {
    method: "POST",
    headers: {
      apikey: SUPABASE_ANON_KEY,
      "Content-Type": "application/json",
    },
    body: JSON.stringify({ email, password }),
  });

  const body = await res.json().catch(() => ({}));
  if (!res.ok) {
    // GoTrue returns 400 "invalid_grant" for a wrong email or password.
    throw new Error(res.status === 400 ? "Incorrect email or password." : `Sign-in failed (HTTP ${res.status}).`);
  }

  const user = body.user || {};
  const appRole = String(user.app_metadata?.role || "patient").toLowerCase();
  const role: UserRole = appRole === "doctor" ? "doctor" : "patient";
  const name: string = user.user_metadata?.name || user.email || email;

  return {
    accessToken: body.access_token,
    userId: user.id,
    role,
    name,
    expiresAt: typeof body.expires_at === "number" ? body.expires_at : null,
  };
}
