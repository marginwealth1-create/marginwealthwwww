"use client";

import { Suspense, useEffect, useState } from "react";
import { useRouter, useSearchParams } from "next/navigation";
import Link from "next/link";
import { useForm } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { z } from "zod";
import { toast } from "sonner";
import { ChevronRight, GraduationCap, Loader2, Wrench, Zap } from "lucide-react";
import { BrandGlyph } from "@/components/layout/BrandGlyph";
import { useBranding } from "@/lib/branding-context";
import { useAuthStore } from "@/stores/authStore";
import { ApiError, AuthAPI, ProfileAPI, setTokens } from "@/lib/api";
import { API_URL, STORAGE_KEYS } from "@/lib/constants";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { InstallPwaButton } from "@/components/common/InstallPwaButton";
import { cn } from "@/lib/utils";
import { FIELD, GOLD_BTN } from "../styles";

const INVALID = "aria-[invalid=true]:border-destructive/60";

const schema = z.object({
  identifier: z.string().min(3, "Enter your user ID or mobile no."),
  password: z.string().min(6, "Minimum 6 characters"),
  two_fa_code: z.string().optional(),
});
type FormValues = z.infer<typeof schema>;

export default function LoginPage() {
  return (
    <Suspense fallback={<LoginSplash subtitle="Loading…" />}>
      <LoginPageInner />
    </Suspense>
  );
}

function LoginSplash({ subtitle }: { subtitle: string }) {
  return (
    <div className="flex min-h-[280px] flex-col items-center justify-center gap-3 text-center">
      <div className="grid size-12 place-items-center rounded-2xl bg-primary/10">
        <Loader2 className="size-5 animate-spin text-primary" />
      </div>
      <div className="space-y-1">
        <p className="text-sm font-medium text-foreground">Signing you in…</p>
        <p className="text-xs text-muted-foreground">{subtitle}</p>
      </div>
    </div>
  );
}

function LoginHeroLogo() {
  const { branding } = useBranding();
  const [imgLoaded, setImgLoaded] = useState(false);
  const logoSrc = branding?.logo_url ? `${API_URL}${branding.logo_url}` : null;
  const alt = (branding?.brand_name ?? "").trim() || "Brand logo";

  return (
    <div className="relative grid size-12 place-items-center overflow-hidden rounded-2xl bg-brand-500/10 ring-1 ring-inset ring-brand-400/25">
      <BrandGlyph className="size-6" />
      {logoSrc && (
        // eslint-disable-next-line @next/next/no-img-element
        <img
          src={logoSrc}
          alt={alt}
          onLoad={() => setImgLoaded(true)}
          onError={() => setImgLoaded(false)}
          className={cn(
            "absolute inset-0 size-full rounded-2xl bg-card object-contain p-1 transition-opacity",
            imgLoaded ? "opacity-100" : "opacity-0",
          )}
        />
      )}
    </div>
  );
}

function LoginPageInner() {
  const router = useRouter();
  const searchParams = useSearchParams();
  const login = useAuthStore((s) => s.login);
  const setUser = useAuthStore((s) => s.setUser);
  const hydrated = useAuthStore((s) => s.hydrated);
  const currentUser = useAuthStore((s) => s.user);
  const setSession = useAuthStore((s) => s.setSession);
  const [showPwd, setShowPwd] = useState(false);
  const [needs2fa, setNeeds2fa] = useState(false);
  const [demoLoading, setDemoLoading] = useState(false);
  // Maintenance popup — shown both when a live session gets kicked here
  // (?maintenance=1, set by the api interceptor) and when a fresh login is
  // rejected with MAINTENANCE_MODE below.
  const [maintenanceMsg, setMaintenanceMsg] = useState<string | null>(null);
  useEffect(() => {
    if (searchParams?.get("maintenance") === "1") {
      setMaintenanceMsg(
        "The platform is under maintenance. Please try again later.",
      );
    }
  }, [searchParams]);

  // Capture a shared referral link's ?ref= BEFORE the user tries the demo,
  // so admin/broker/sub-broker attribution survives demo-login → logout →
  // register (the URL query is lost across those hops). Persisted under a key
  // clearTokens() never touches; the register page consumes it on signup.
  const urlRef = (searchParams?.get("ref") || "").trim().toUpperCase();
  useEffect(() => {
    if (typeof window !== "undefined" && urlRef) {
      window.localStorage.setItem(STORAGE_KEYS.referralCode, urlRef);
    }
  }, [urlRef]);

  useEffect(() => {
    if (!hydrated || !currentUser) return;
    const hasRefresh =
      typeof window !== "undefined" &&
      !!window.localStorage.getItem(STORAGE_KEYS.refreshToken);
    if (hasRefresh) {
      router.replace("/dashboard");
    } else {
      try {
        window.localStorage.removeItem("nb.auth");
      } catch {
        /* ignore */
      }
      setUser(null);
    }
  }, [hydrated, currentUser, router, setUser]);

  const impAccess = searchParams?.get("access");
  const impRefresh = searchParams?.get("refresh");
  const isImpersonating = !!(impAccess && impRefresh);
  const [impersonationFailed, setImpersonationFailed] = useState(false);

  useEffect(() => {
    if (!isImpersonating || !impAccess || !impRefresh) return;
    setTokens(impAccess, impRefresh);
    router.prefetch("/dashboard");
    ProfileAPI.me()
      .then((u: any) => {
        setUser(u as any);
        router.replace("/dashboard");
      })
      .catch(() => {
        toast.error("Impersonation token rejected");
        setImpersonationFailed(true);
      });
  }, [isImpersonating, impAccess, impRefresh, router, setUser]);

  const form = useForm<FormValues>({
    resolver: zodResolver(schema),
    defaultValues: { identifier: "", password: "", two_fa_code: "" },
  });
  const errors = form.formState.errors;

  async function handleDemoLogin() {
    setDemoLoading(true);
    try {
      const pair = await AuthAPI.demoLogin();
      setSession(pair as any);
      toast.success("Demo account ready — ₹50,00,000 virtual balance");
      router.push("/dashboard");
    } catch {
      toast.error("Could not start demo. Please try again.");
    } finally {
      setDemoLoading(false);
    }
  }

  async function onSubmit(values: FormValues) {
    try {
      await login(values.identifier, values.password, values.two_fa_code || undefined);
      toast.success("Welcome back");
      router.push("/dashboard");
    } catch (err) {
      if (err instanceof ApiError) {
        if (err.code === "TWO_FA_REQUIRED") {
          setNeeds2fa(true);
          toast.info("Enter your 2FA code to continue");
          return;
        }
        if (err.code === "MAINTENANCE_MODE") {
          // Pool locked by the admin → prominent popup, not a toast.
          setMaintenanceMsg(err.message);
          return;
        }
        toast.error(err.message);
      } else {
        toast.error("Login failed. Please try again.");
      }
    }
  }

  if (isImpersonating && !impersonationFailed) {
    return <LoginSplash subtitle="Redirecting to your dashboard" />;
  }

  if (!hydrated) {
    return <LoginSplash subtitle="Restoring your session…" />;
  }

  if (currentUser) {
    return <LoginSplash subtitle="Redirecting to your dashboard" />;
  }

  return (
    <div>
      {maintenanceMsg && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4"
          onClick={() => setMaintenanceMsg(null)}
        >
          <div
            className="w-full max-w-sm rounded-2xl bg-card p-6 text-center shadow-2xl"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="mx-auto mb-3 grid size-12 place-items-center rounded-full bg-amber-500/15 text-amber-500">
              <Wrench className="size-6" />
            </div>
            <h3 className="text-lg font-semibold">Under maintenance</h3>
            <p className="mt-1.5 text-sm text-muted-foreground">{maintenanceMsg}</p>
            <Button className="mt-5 w-full" onClick={() => setMaintenanceMsg(null)}>
              OK
            </Button>
          </div>
        </div>
      )}

      <LoginHeroLogo />
      <h1 className="mt-5 font-display text-3xl font-bold tracking-tight text-foreground">
        Welcome back
      </h1>
      <p className="mt-1.5 text-pretty text-sm text-muted-foreground">
        Sign in with your user ID or registered mobile number
      </p>

      <form onSubmit={form.handleSubmit(onSubmit)} className="mt-7 space-y-5">
        <div className="space-y-2">
          <Label htmlFor="identifier" className="text-foreground/85">
            User ID or mobile
          </Label>
          <Input
            id="identifier"
            placeholder="K7M2QX or 9999900000"
            autoComplete="username"
            aria-invalid={!!errors.identifier}
            aria-describedby={errors.identifier ? "identifier-error" : undefined}
            className={cn(FIELD, INVALID)}
            {...form.register("identifier")}
          />
          {errors.identifier && (
            <p id="identifier-error" className="text-xs text-destructive">
              {errors.identifier.message}
            </p>
          )}
        </div>

        <div className="space-y-2">
          <div className="flex items-center justify-between">
            <Label htmlFor="password" className="text-foreground/85">
              Password
            </Label>
            {/* -my-2 py-2: a taller tap target without moving the row. */}
            <Link
              href="/forgot-password"
              className="-my-2 py-2 text-sm font-medium text-gold hover:text-gold/80"
            >
              Forgot password?
            </Link>
          </div>
          <div className="relative">
            <Input
              id="password"
              type={showPwd ? "text" : "password"}
              autoComplete="current-password"
              aria-invalid={!!errors.password}
              aria-describedby={errors.password ? "password-error" : undefined}
              className={cn(FIELD, INVALID, "pr-16")}
              {...form.register("password")}
            />
            <button
              type="button"
              className="absolute inset-y-0 right-0 rounded-r-xl px-4 text-xs font-semibold text-muted-foreground hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-gold/60"
              onClick={() => setShowPwd((v) => !v)}
              aria-label={showPwd ? "Hide password" : "Show password"}
              aria-controls="password"
            >
              {showPwd ? "Hide" : "Show"}
            </button>
          </div>
          {errors.password && (
            <p id="password-error" className="text-xs text-destructive">
              {errors.password.message}
            </p>
          )}
        </div>

        {needs2fa && (
          <div className="space-y-2">
            <Label htmlFor="two_fa_code" className="text-foreground/85">
              2FA code
            </Label>
            <Input
              id="two_fa_code"
              inputMode="numeric"
              maxLength={6}
              placeholder="123456"
              autoComplete="one-time-code"
              className={cn(FIELD, "tracking-[0.3em]")}
              {...form.register("two_fa_code")}
            />
          </div>
        )}

        <Button type="submit" className={GOLD_BTN} loading={form.formState.isSubmitting}>
          Sign in
        </Button>
      </form>

      <p className="mt-4 text-center text-sm text-muted-foreground">
        New here?{" "}
        <Link
          href={urlRef ? `/register?ref=${encodeURIComponent(urlRef)}` : "/register"}
          className="font-semibold text-gold hover:text-gold/80"
        >
          Open an account
        </Link>
      </p>

      <div className="my-6 flex items-center gap-3 text-xs text-muted-foreground">
        <span className="h-px flex-1 bg-white/10" />
        or
        <span className="h-px flex-1 bg-white/10" />
      </div>

      {/* Own spinner in the icon tile (not Button's `loading`) so the label
          doesn't shift while the demo session starts. */}
      <Button
        type="button"
        variant="outline"
        className="h-auto min-h-14 w-full justify-start gap-3 whitespace-normal rounded-xl border-brand-400/25 bg-brand-500/[0.07] px-3.5 py-2.5 text-left hover:bg-brand-500/[0.14] hover:text-foreground"
        onClick={handleDemoLogin}
        disabled={demoLoading}
        aria-busy={demoLoading}
      >
        <span className="grid size-9 shrink-0 place-items-center rounded-lg bg-brand-500/15 text-brand-300">
          {demoLoading ? <Loader2 className="animate-spin" /> : <Zap />}
        </span>
        <span className="min-w-0 flex-1">
          <span className="block text-sm font-semibold">Login demo account</span>
          <span className="block text-xs font-normal tabular-nums text-muted-foreground">
            ₹50,00,000 virtual funds
          </span>
        </span>
        <ChevronRight className="text-muted-foreground" />
      </Button>

      <div className="mt-5 flex flex-wrap items-center justify-center gap-x-4 gap-y-2">
        <InstallPwaButton variant="compact" />
        <TelegramLink />
      </div>

      <section aria-labelledby="training-notice" className="mt-6 border-t border-white/10 pt-5">
        <div className="flex flex-wrap items-center gap-2">
          <GraduationCap aria-hidden className="size-4 text-brand-300" />
          <h2 id="training-notice" className="text-xs font-semibold text-foreground/90">
            Educational &amp; Training Notice
          </h2>
          <span className="rounded-full bg-brand-500/15 px-2 py-0.5 text-[10px] font-semibold text-brand-200">
            Zero Risk
          </span>
        </div>
        <p className="mt-2 text-xs leading-relaxed text-foreground/75">
          No real money involved. This is a Virtual Trading Application which has all features to trade.
        </p>
        <p className="mt-1 text-xs leading-relaxed text-muted-foreground">
          This application is used for exchanging views on markets for individual students for training purpose only.
        </p>
      </section>
    </div>
  );
}

/** Per-admin Telegram link — shows ONLY when the resolved brand (this
 *  admin's referral / custom domain) has a telegram_link set. Renders http(s)
 *  links only so a stored value can never become a javascript: href. */
function TelegramLink() {
  const { branding } = useBranding();
  const link = (branding?.telegram_link ?? "").trim();
  if (!link || !/^https?:\/\//i.test(link)) return null;
  return (
    <a
      href={link}
      target="_blank"
      rel="noopener noreferrer"
      className="text-xs font-medium text-muted-foreground hover:text-foreground"
    >
      Join us on Telegram
    </a>
  );
}
