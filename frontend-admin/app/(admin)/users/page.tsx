"use client";

import { Suspense, useEffect, useMemo, useRef, useState } from "react";
import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { useQuery } from "@tanstack/react-query";
import { Plus, Search, TrendingDown, TrendingUp } from "lucide-react";
import { UsersAPI } from "@/lib/api";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { PageHeader } from "@/components/common/PageHeader";
import { DataTable, type Column } from "@/components/common/DataTable";
import { StatusPill } from "@/components/common/StatusPill";
import { UserActionMenu, LiveTradeStatsDialog } from "@/components/admin/UserActionMenu";
import { OwnerBadge } from "@/components/admin/OwnerBadge";
import { LedgerSheet } from "@/components/admin/LedgerSheet";
import { saveUsersQuery } from "@/components/layout/adminNav";
import { useAdminAuthStore } from "@/stores/authStore";

/**
 * Cadence at which the admin Users table re-fetches per-user live stats
 * (available balance, open P&L, equity).
 *
 * Customer-facing terminals throttle their websocket display at 200 ms
 * (matches the 250 ms backend tick loop). For the admin overview table,
 * 1.5 s strikes a balance: fast enough for "live" feel + red/green color
 * shifts, slow enough that 50-row tables don't hammer the backend.
 *
 * Per row the backend does ONE wallet query + ONE positions query for
 * the whole page (batched via $in), then parallel LTP fan-out across
 * unique tokens — so the per-tick cost scales with unique tokens, not
 * row count.
 */
const LIVE_STATS_REFETCH_MS = 1500;

type LiveStat = {
  user_id: string;
  available_balance: string;
  open_pnl: string;
  equity: string;
  used_margin: string;
  credit_limit: string;
};

/**
 * Writes Users-list filters into the URL. Replaces the current entry (filter
 * tweaks don't stack up behind Back) and, unlike router.replace, costs no
 * server round trip. Builds on the live URL, not a render's searchParams, so
 * the debounced search can't undo a select picked meanwhile. Any filter
 * change goes back to page 1.
 */
function setParams(patch: Record<string, string | number>) {
  const p = new URLSearchParams(window.location.search);
  if (!("page" in patch)) p.delete("page");
  for (const [k, v] of Object.entries(patch)) {
    if (!v || (k === "page" && v === 1) || (k === "mode" && v === "live")) p.delete(k);
    else p.set(k, String(v));
  }
  const qs = p.toString();
  window.history.replaceState(null, "", qs ? `/users?${qs}` : "/users");
}

export default function AdminUsersPage() {
  // useSearchParams must sit inside Suspense for the static prerender.
  return (
    <Suspense fallback={null}>
      <AdminUsersInner />
    </Suspense>
  );
}

function AdminUsersInner() {
  const me = useAdminAuthStore((s) => s.admin);
  // Every list filter lives in the URL (?mode=demo&q=…&status=…&activity=…
  // &sort=…&page=2), so Back from a user's profile — browser, phone or the
  // installed PWA, all history navigation — lands on the exact list left.
  // activity: active / inactive = traded or not in the last 7 days, never =
  // no trade ever; sort by balance or this week's P&L.
  const sp = useSearchParams();
  const mode: "live" | "demo" = sp?.get("mode") === "demo" ? "demo" : "live";
  const page = Math.max(1, Number(sp?.get("page")) || 1);
  const status = sp?.get("status") ?? "";
  const activity = sp?.get("activity") ?? "";
  const sort = sp?.get("sort") ?? "";
  const q = sp?.get("q") ?? "";
  // The nav's Users links reopen this list as it stands (adminNav.navLink).
  const qs = sp?.toString() ?? "";
  useEffect(() => saveUsersQuery(qs), [qs]);
  const setPage = (n: number) => {
    if (n !== page) setParams({ page: n });
  };
  // The search box types freely and settles into the URL after 300 ms; a URL
  // change from elsewhere (Back, the Users tab) refills it.
  const [qInput, setQInput] = useState(q);
  const sentQ = useRef(q);
  useEffect(() => {
    if (q !== sentQ.current) {
      sentQ.current = q;
      setQInput(q);
    }
  }, [q]);
  useEffect(() => {
    const next = qInput.trim();
    if (next === sentQ.current) return;
    const t = setTimeout(() => {
      sentQ.current = next;
      setParams({ q: next });
    }, 300);
    return () => clearTimeout(t);
  }, [qInput]);
  const [ledgerUser, setLedgerUser] = useState<any | null>(null);
  const [statsUser, setStatsUser] = useState<any | null>(null);
  const pageSize = 20;

  const { data, isFetching } = useQuery({
    queryKey: ["admin", "users", { q, status, activity, sort, mode, page, pageSize }],
    queryFn: () =>
      UsersAPI.list({
        q: q || undefined,
        status: status || undefined,
        activity: activity || undefined,
        sort: sort || undefined,
        mode,
        page,
        page_size: pageSize,
      }),
  });

  // ── Live stats poll ─────────────────────────────────────────────
  // Drives the AVAILABLE / OPEN P&L / EQUITY columns. We pass the ids
  // of the current page so the backend only computes for what's
  // visible. Skips the request entirely while the page list is still
  // loading.
  const visibleUserIds = useMemo<string[]>(
    () => (data?.items ?? []).map((u: any) => u.id),
    [data?.items],
  );

  const liveStatsQuery = useQuery({
    queryKey: ["admin", "users", "live-stats", visibleUserIds.join(",")],
    queryFn: () => UsersAPI.liveStats(visibleUserIds),
    enabled: visibleUserIds.length > 0,
    refetchInterval: LIVE_STATS_REFETCH_MS,
    refetchOnWindowFocus: false,
    staleTime: 0,
  });

  const liveStatsMap = useMemo<Record<string, LiveStat>>(() => {
    const m: Record<string, LiveStat> = {};
    for (const row of liveStatsQuery.data?.items ?? []) {
      m[row.user_id] = row;
    }
    return m;
  }, [liveStatsQuery.data]);

  /**
   * Pick the freshest value for a given user/field. Prefers the live
   * poll, falls back to the value embedded in the user list payload
   * (the static wallet snapshot) so the column never blinks to "—"
   * during the first 1.5 s after page load.
   */
  function pickBalance(r: any): number {
    const live = liveStatsMap[r.id];
    if (live) return Number(live.available_balance) + Number(live.used_margin);
    const w = r.wallet;
    return Number(w?.available_balance ?? 0) + Number(w?.used_margin ?? 0);
  }

  function pickOpenPnl(r: any): number | null {
    const live = liveStatsMap[r.id]?.open_pnl;
    return live != null ? Number(live) : null;
  }

  function pickEquity(r: any): number | null {
    const live = liveStatsMap[r.id];
    if (live) return Number(live.available_balance) + Number(live.used_margin) + Number(live.open_pnl);
    return null;
  }

  function pickMargin(r: any): number {
    const live = liveStatsMap[r.id]?.used_margin;
    if (live != null) return Number(live);
    return Number(r.wallet?.used_margin ?? 0);
  }

  const columns: Column<any>[] = [
    {
      key: "user_code",
      header: "Code",
      render: (r) => <span className="font-mono text-xs">{r.user_code}</span>,
    },
    { key: "full_name", header: "Name" },
    {
      key: "email",
      header: "Email",
      className: "max-w-[240px] truncate",
    },
    { key: "mobile", header: "Mobile" },
    {
      key: "owner",
      header: "Owner",
      render: (r) => <OwnerBadge row={r} me={me} />,
    },
    {
      key: "status",
      header: "Status",
      render: (r) => <StatusPill status={r.status} />,
    },
    {
      key: "ledger",
      header: "LEDGER",
      align: "center",
      render: (r: any) => (
        <Button
          size="sm"
          variant="outline"
          className="h-7 w-7 p-0 font-mono font-semibold border-primary/50 text-primary hover:bg-primary hover:text-primary-foreground"
          title="View ledger / Adjust wallet"
          onClick={(e) => {
            e.stopPropagation();
            setLedgerUser(r);
          }}
        >
          L
        </Button>
      ),
    },
    {
      key: "stats",
      header: "STATS",
      align: "center",
      render: (r: any) => (
        <Button
          size="sm"
          variant="outline"
          className="h-7 w-7 p-0 font-mono font-semibold border-info/50 text-info hover:bg-info hover:text-info-foreground"
          title="Live trading stats"
          onClick={(e) => {
            e.stopPropagation();
            setStatsUser(r);
          }}
        >
          S
        </Button>
      ),
    },
    {
      key: "positions",
      header: "POSITION",
      align: "center",
      render: (r: any) => (
        <Button
          asChild
          size="sm"
          variant="outline"
          className="h-7 w-7 p-0 font-mono font-semibold border-atm/50 text-atm hover:bg-atm hover:text-atm-foreground"
          title="View positions"
          onClick={(e) => e.stopPropagation()}
        >
          <Link href={`/positions?user_id=${r.id}`}>P</Link>
        </Button>
      ),
    },
    {
      key: "balance",
      header: "BALANCE",
      align: "right",
      render: (r: any) => <MoneyCell value={pickBalance(r)} muted />,
    },
    {
      key: "open_pnl",
      header: "OPEN P&L",
      align: "right",
      render: (r: any) => <PnlCell value={pickOpenPnl(r)} />,
    },
    {
      key: "equity",
      header: "EQUITY",
      align: "right",
      render: (r: any) => {
        const bal = pickBalance(r);
        const eq = pickEquity(r);
        return <EquityCell available={bal} equity={eq} />;
      },
    },
    {
      key: "weekly_pnl",
      header: "Weekly PnL",
      align: "right",
      render: (r) => {
        const v = Number(r.wallet?.weekly_closed_pnl ?? 0);
        if (!v) return <span className="text-sm text-muted-foreground">—</span>;
        const up = v > 0;
        return (
          <span
            className={`text-sm font-semibold tabular-nums ${up ? "text-emerald-500" : "text-destructive"}`}
            title="Billing statement Net P&L this week (Mon → now, IST), net of brokerage"
          >
            {up ? "+" : "−"}₹
            {Math.abs(v).toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}
          </span>
        );
      },
    },
    {
      key: "settlement",
      header: "Settlement",
      align: "right",
      render: (r) => {
        const v = Number(r.wallet?.settlement_outstanding ?? 0);
        if (v <= 0) return <span className="text-sm text-muted-foreground">—</span>;
        return (
          <span
            className="text-sm font-semibold tabular-nums text-destructive"
            title="Loss the wallet couldn't cover (went below ₹0) — settlement outstanding"
          >
            ₹{v.toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}
          </span>
        );
      },
    },
    {
      key: "actions",
      header: "",
      align: "right",
      render: (r) => (
        <div className="flex justify-end">
          <UserActionMenu user={r} />
        </div>
      ),
    },
  ];

  const total = data?.meta?.total ?? 0;
  const totalPages = data?.meta?.total_pages ?? 1;
  const isDemo = mode === "demo";

  return (
    <div className="space-y-4">
      <PageHeader
        title={isDemo ? "Demo users" : "All users"}
        description={`${total} ${isDemo ? "demo" : ""} users`}
        className="flex-row items-center justify-between"
        actions={
          <Button asChild className="h-11 md:h-10">
            <Link href="/users/new">
              <Plus className="size-4" /> New user
            </Link>
          </Button>
        }
      />

      {/* Live / Demo mode toggle */}
      <div className="flex w-full rounded-lg border border-border bg-muted/40 p-1 md:inline-flex md:w-auto">
        <button
          onClick={() => setParams({ mode: "live" })}
          className={`min-h-11 flex-1 rounded-md px-4 py-1.5 text-sm font-semibold transition-colors md:min-h-0 md:flex-none md:text-xs ${
            !isDemo
              ? "bg-background shadow text-foreground"
              : "text-muted-foreground hover:text-foreground"
          }`}
        >
          Live
        </button>
        <button
          onClick={() => setParams({ mode: "demo" })}
          className={`min-h-11 flex-1 rounded-md px-4 py-1.5 text-sm font-semibold transition-colors md:min-h-0 md:flex-none md:text-xs ${
            isDemo
              ? "bg-amber-500/20 shadow text-amber-500"
              : "text-muted-foreground hover:text-foreground"
          }`}
        >
          Demo
        </button>
      </div>

      {isDemo && (
        <div className="flex items-center gap-2 rounded-md border border-amber-500/30 bg-amber-500/5 px-3 py-2 text-xs text-amber-500">
          <span className="font-semibold">Demo mode</span>
          <span className="text-muted-foreground">— Showing demo accounts only. Data is virtual and does not affect real P&amp;L or payments.</span>
        </div>
      )}

      {/* Phones: search full width, then the selects two to a row, so every
          filter sits above the fold at 44 px. md+: the one-row bar as before. */}
      <div className="grid grid-cols-2 gap-2 md:flex md:flex-wrap md:items-center">
        <div className="relative col-span-2 md:min-w-[220px] md:flex-1">
          <Search className="pointer-events-none absolute left-3 top-1/2 size-4 -translate-y-1/2 text-muted-foreground" />
          <Input
            value={qInput}
            onChange={(e) => setQInput(e.target.value)}
            placeholder="Search code / email / mobile / name"
            aria-label="Search users"
            enterKeyHint="search"
            className="h-11 pl-9 text-base md:h-10 md:text-sm"
          />
        </div>
        <select
          value={status}
          onChange={(e) => setParams({ status: e.target.value })}
          className="h-11 w-full min-w-0 rounded-md border border-border bg-background px-3 text-sm md:h-10 md:w-auto"
          aria-label="Status"
        >
          <option value="">All statuses</option>
          <option value="ACTIVE">Active</option>
          <option value="PENDING">Pending</option>
          <option value="BLOCKED">Blocked</option>
          <option value="CLOSED">Closed</option>
        </select>
        <select
          value={activity}
          onChange={(e) => setParams({ activity: e.target.value })}
          className="h-11 w-full min-w-0 rounded-md border border-border bg-background px-3 text-sm md:h-10 md:w-auto"
          aria-label="Trading activity"
        >
          <option value="">Active + inactive</option>
          <option value="active">Active (traded in 7 days)</option>
          <option value="inactive">Inactive (no trade in 7 days)</option>
          <option value="never">Never traded</option>
        </select>
        <select
          value={sort}
          onChange={(e) => setParams({ sort: e.target.value })}
          className="h-11 w-full min-w-0 rounded-md border border-border bg-background px-3 text-sm md:h-10 md:w-auto"
          aria-label="Sort users"
        >
          <option value="">Newest first</option>
          <option value="funds_desc">Funds: high to low</option>
          <option value="funds_asc">Funds: low to high</option>
          <option value="pnl_desc">Weekly P&amp;L: high to low</option>
          <option value="pnl_asc">Weekly P&amp;L: low to high</option>
        </select>
        {!isDemo && <LiveBadge fetching={liveStatsQuery.isFetching} />}
      </div>

      {/* Desktop: full data table. Hidden on phones because 14 columns
          don't fit and the horizontal-scroll experience is awkward
          (operator flagged: "kuch dikhta hi nahi"). */}
      <div className="hidden md:block">
        <DataTable
          columns={columns}
          rows={data?.items}
          keyExtractor={(r) => r.id}
          loading={isFetching && !data}
          empty="No users match the current filters."
        />
      </div>

      {/* Mobile: stacked card list — same data, tap-friendly layout. */}
      <div className="space-y-2 md:hidden">
        {isFetching && !data && (
          <div className="rounded-lg border border-border bg-card p-6 text-center text-sm text-muted-foreground">
            Loading…
          </div>
        )}
        {!isFetching && (!data?.items || data.items.length === 0) && (
          <div className="rounded-lg border border-dashed border-border bg-card p-6 text-center text-sm text-muted-foreground">
            No users match the current filters.
          </div>
        )}
        {data?.items?.map((r: any) => (
          <UserMobileCard
            key={r.id}
            r={r}
            me={me}
            balance={pickBalance(r)}
            openPnl={pickOpenPnl(r)}
            equity={pickEquity(r)}
            onLedger={() => setLedgerUser(r)}
            onStats={() => setStatsUser(r)}
          />
        ))}
      </div>

      {totalPages > 1 && (
        <div className="flex items-center justify-end gap-2 text-xs text-muted-foreground">
          <span className="mr-auto md:mr-0">
            Page {page} of {totalPages}
          </span>
          <Button
            variant="outline"
            size="sm"
            className="h-11 px-5 md:h-8 md:px-3"
            disabled={page <= 1}
            onClick={() => setPage(page - 1)}
          >
            Prev
          </Button>
          <Button
            variant="outline"
            size="sm"
            className="h-11 px-5 md:h-8 md:px-3"
            disabled={page >= totalPages}
            onClick={() => setPage(page + 1)}
          >
            Next
          </Button>
        </div>
      )}

      <LedgerSheet
        open={!!ledgerUser}
        onClose={() => setLedgerUser(null)}
        user={ledgerUser}
      />
      {statsUser && (
        <LiveTradeStatsDialog
          open={!!statsUser}
          userId={statsUser.id}
          userCode={statsUser.user_code}
          fullName={statsUser.full_name || ""}
          onClose={() => setStatsUser(null)}
        />
      )}
    </div>
  );
}

/* ─────────────────────────────────────────────────────────────────── */
/* Cells                                                                */
/* ─────────────────────────────────────────────────────────────────── */

function MoneyCell({ value, muted }: { value: number; muted?: boolean }) {
  return (
    <span
      className={`text-sm font-semibold tabular-nums ${
        muted ? "text-foreground/90" : ""
      }`}
    >
      ₹{value.toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}
    </span>
  );
}

/**
 * Open P&L cell — green for profit, red for loss, muted for exactly 0
 * (or while live stats are still loading). The arrow icon is tinted to
 * match so the cell remains scannable at a glance across many rows.
 */
function PnlCell({ value }: { value: number | null }) {
  if (value == null) {
    return <span className="text-sm text-muted-foreground">—</span>;
  }
  if (value === 0) {
    return (
      <span className="text-sm font-semibold tabular-nums text-muted-foreground">
        ₹0.00
      </span>
    );
  }
  const positive = value > 0;
  const formatted = `₹${Math.abs(value).toLocaleString("en-IN", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  })}`;
  return (
    <span
      className={`inline-flex items-center justify-end gap-1 text-sm font-semibold tabular-nums ${
        positive ? "text-emerald-400" : "text-destructive"
      }`}
    >
      {positive ? (
        <TrendingUp className="h-3.5 w-3.5" />
      ) : (
        <TrendingDown className="h-3.5 w-3.5" />
      )}
      {positive ? "+" : "−"}
      {formatted}
    </span>
  );
}

/**
 * "Left balance" — what the user's effective equity is right now
 * (available + open P&L). Colors against the available baseline:
 *   • emerald when equity > available (open P&L is profitable)
 *   • red     when equity < available (open P&L is loss)
 *   • neutral when equal (no open positions / break-even)
 */
function EquityCell({
  available,
  equity,
}: {
  available: number;
  equity: number | null;
}) {
  if (equity == null) {
    return <MoneyCell value={available} muted />;
  }
  const delta = equity - available;
  const tone =
    delta > 0
      ? "text-emerald-400"
      : delta < 0
        ? "text-destructive"
        : "text-foreground/90";
  return (
    <span className={`text-sm font-semibold tabular-nums ${tone}`}>
      ₹{equity.toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}
    </span>
  );
}

/**
 * Small "Live" indicator above the table — pulses a green dot while the
 * 1.5s poll is in-flight so operators can see at a glance that the
 * live columns are refreshing.
 */
function LiveBadge({ fetching }: { fetching: boolean }) {
  return (
    <span className="ml-auto inline-flex items-center gap-1.5 self-center rounded-full border border-emerald-500/30 bg-emerald-500/10 px-2.5 py-1 text-[10px] font-medium uppercase tracking-wider text-emerald-300">
      <span className="relative inline-flex h-1.5 w-1.5">
        <span
          className={`absolute inline-flex h-full w-full rounded-full bg-emerald-400 opacity-75 ${
            fetching ? "animate-ping" : ""
          }`}
        />
        <span className="relative inline-flex h-1.5 w-1.5 rounded-full bg-emerald-400" />
      </span>
      Live · {(LIVE_STATS_REFETCH_MS / 1000).toFixed(1)}s
    </span>
  );
}

/* ─────────────────────────────────────────────────────────────────── */
/* Mobile user card                                                     */
/* ─────────────────────────────────────────────────────────────────── */

/**
 * Compact card representation of a user row for phones (<md). Shows
 * the essentials — identifier, contact, status, owner — plus the
 * three live money metrics in a 3-up mini-grid, and surfaces the same
 * L/S/P quick actions + UserActionMenu the table has on desktop.
 *
 * Reuses the exact same data picks the table does so values never
 * drift between the two views.
 */
function UserMobileCard({
  r,
  me,
  balance,
  openPnl,
  equity,
  onLedger,
  onStats,
}: {
  r: any;
  me: any;
  balance: number;
  openPnl: number | null;
  equity: number | null;
  onLedger: () => void;
  onStats: () => void;
}) {
  const weeklyPnl = Number(r.wallet?.weekly_closed_pnl ?? 0);
  const settlementDue = Number(r.wallet?.settlement_outstanding ?? 0);

  return (
    <div className="overflow-hidden rounded-xl border border-border bg-gradient-to-br from-card to-card/60 p-3 shadow-sm transition-shadow hover:shadow-md">
      {/* Row 1: user_code + status pill on the left, action menu on the
          right. Owner / Transferred chips moved to their own row below
          (operator complaint: code + status + broker-name + transferred
          + menu were colliding on 360 px screens — chips visually overlapped). */}
      <div className="flex items-start justify-between gap-2">
        {/* Code, status and name open the profile — one tap, not ⋯ → View. */}
        <Link href={`/users/${r.id}`} className="min-w-0 flex-1 rounded-md">
          <div className="flex flex-wrap items-center gap-1.5">
            <span className="rounded-md bg-primary/10 px-1.5 py-0.5 font-mono text-[11px] font-semibold text-primary">
              {r.user_code}
            </span>
            <StatusPill status={r.status} />
          </div>
          <div className="mt-1.5 truncate text-sm font-semibold" title={r.full_name}>
            {r.full_name || "—"}
          </div>
        </Link>
        <div className="shrink-0 [&>button]:size-11">
          <UserActionMenu user={r} />
        </div>
      </div>

      {/* Row 2: contact info */}
      <div className="mt-0.5 flex min-w-0 items-center gap-2 text-[11px] text-muted-foreground">
        {r.email && <span className="min-w-0 flex-1 truncate">{r.email}</span>}
        {r.mobile && (
          <a
            href={`tel:${r.mobile}`}
            className="ml-auto inline-flex min-h-11 shrink-0 items-center font-tabular text-xs text-primary"
            onClick={(e) => e.stopPropagation()}
          >
            {r.mobile}
          </a>
        )}
      </div>

      {/* Row 3: owner / transferred chips — own row so long broker
          names ("Sub-broker shyamlal-trading") don't crash into the
          status pill. Wraps gracefully when both chips are present. */}
      <div className="mt-1.5 flex flex-wrap items-center gap-1.5 [&_span]:max-w-full [&_span]:truncate">
        <OwnerBadge row={r} me={me} />
      </div>

      {/* Money strip — 3 live metrics in a single tight row */}
      <div className="mt-3 grid grid-cols-3 gap-2 rounded-lg bg-muted/30 p-2">
        <MoneyTile label="Balance" value={balance} tone="neutral" />
        <MoneyTile label="Open P&L" value={openPnl} tone="pnl" />
        <MoneyTile label="Equity" value={equity} tone="equity" base={balance} />
      </div>

      {/* Weekly realised P&L (Mon → now) — only render when non-zero */}
      {weeklyPnl !== 0 && (
        <div
          className={`mt-2 flex items-center justify-between rounded-md border px-2.5 py-1.5 text-[11px] ${
            weeklyPnl > 0
              ? "border-emerald-500/30 bg-emerald-500/10 text-emerald-600 dark:text-emerald-400"
              : "border-destructive/30 bg-destructive/10 text-destructive"
          }`}
        >
          <span>Weekly P&L</span>
          <span className="font-semibold tabular-nums">
            {weeklyPnl > 0 ? "+" : "−"}₹
            {Math.abs(weeklyPnl).toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}
          </span>
        </div>
      )}

      {/* Loss / charges the wallet couldn't cover when they were booked —
          outside Balance and Weekly P&L (informational; not auto-recovered
          from deposits). */}
      {settlementDue > 0 && (
        <div
          className="mt-1.5 flex items-center justify-between rounded-md border border-amber-500/30 bg-amber-500/10 px-2.5 py-1.5 text-[11px] text-amber-600 dark:text-amber-400"
          title="Loss or charges the wallet couldn't cover at the time (settlement outstanding)"
        >
          <span>Settlement due</span>
          <span className="font-semibold tabular-nums">
            ₹{settlementDue.toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}
          </span>
        </div>
      )}

      {/* Quick actions row — same L / S / P as table desktop, but full
          tap-target friendly with labels. */}
      <div className="mt-3 grid grid-cols-3 gap-2">
        <Button
          size="sm"
          variant="outline"
          className="h-11 border-primary/40 text-primary hover:bg-primary hover:text-primary-foreground"
          onClick={onLedger}
        >
          Ledger
        </Button>
        <Button
          size="sm"
          variant="outline"
          className="h-11 border-info/40 text-info hover:bg-info hover:text-info-foreground"
          onClick={onStats}
        >
          Stats
        </Button>
        <Button asChild size="sm" variant="outline" className="h-11 border-atm/40 text-atm hover:bg-atm hover:text-atm-foreground">
          <Link href={`/positions?user_id=${r.id}`}>Positions</Link>
        </Button>
      </div>
    </div>
  );
}

/**
 * Compact money tile used inside UserMobileCard's 3-up strip. Pure
 * presentation — `tone` selects color tint, `base` lets the equity
 * variant compare against the available balance to pick green/red.
 */
function MoneyTile({
  label,
  value,
  tone,
  base,
}: {
  label: string;
  value: number | null;
  tone: "neutral" | "pnl" | "equity";
  base?: number;
}) {
  const display =
    value == null
      ? "—"
      : `₹${value.toLocaleString("en-IN", {
          minimumFractionDigits: 2,
          maximumFractionDigits: 2,
        })}`;

  let valueClass = "text-foreground";
  if (tone === "pnl" && value != null && value !== 0) {
    valueClass = value > 0 ? "text-emerald-500" : "text-destructive";
  } else if (tone === "equity" && value != null && base != null) {
    const delta = value - base;
    valueClass =
      delta > 0 ? "text-emerald-500" : delta < 0 ? "text-destructive" : "text-foreground";
  }

  return (
    <div className="min-w-0">
      <div className="text-[10px] uppercase tracking-wider text-muted-foreground">
        {label}
      </div>
      <div className={`mt-0.5 truncate font-tabular text-xs font-semibold ${valueClass}`} title={display}>
        {display}
      </div>
    </div>
  );
}
