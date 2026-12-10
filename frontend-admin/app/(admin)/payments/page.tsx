"use client";

import { useMemo, useState } from "react";
import { useSearchParams } from "next/navigation";
import { PageHeader } from "@/components/common/PageHeader";
import { RejectedPanel } from "@/components/admin/payments/RejectedPanel";
import { HistoryPanel } from "@/components/admin/payments/HistoryPanel";
import { SettlementRequestsPanel } from "@/components/admin/payments/SettlementRequestsPanel";
import { cn } from "@/lib/utils";
import { useAdminAuthStore } from "@/stores/authStore";
import { canSee, type PermissionKey } from "@/lib/permissions";

// Deposits, Gateway Payments, Withdrawals, Bank Accounts and Rules tabs are
// gone (operator, 10 Dec): users no longer request deposits / withdrawals —
// the admin does every one with Add Fund / Deduct Fund on the user. Old
// requests, pending ones included, stay visible read-only under History.
type Tab = "settlements" | "history" | "rejected";

type TabDef = {
  id: Tab;
  label: string;
  description: string;
  // When set, the tab is hidden unless `canSee(admin, perm)` returns true.
  perm?: PermissionKey;
};

const TABS: TabDef[] = [
  // Settlement Requests — queued automatically when an `auto_settlement
  // = false` user's wallet goes negative. Admin approval is what
  // floors the wallet to 0 and books the shortfall into
  // settlement_outstanding (the auto-mode flow lives in wallet_service).
  { id: "settlements", label: "Settlement Requests", description: "Pending settlements from auto-OFF users awaiting admin approval. Approve floors the balance to ₹0 and books the shortfall.", perm: "deposits" },
  { id: "history", label: "History", description: "Every past deposit and withdrawal request across all users — filterable by type, status, user or UTR. New deposits / withdrawals are done with Add Fund / Deduct Fund on the user." },
  { id: "rejected", label: "Rejected", description: "Read-only history of all rejected deposits and withdrawals with the reason given." },
];

export default function PaymentsPage() {
  const sp = useSearchParams();
  const admin = useAdminAuthStore((s) => s.admin);
  const visibleTabs = useMemo(
    () => TABS.filter((t) => !t.perm || canSee(admin, t.perm)),
    [admin],
  );

  const asked = sp.get("tab") as Tab | null;
  const initialTab = visibleTabs.find((t) => t.id === asked)?.id ?? visibleTabs[0]?.id ?? "history";
  const [tab, setTab] = useState<Tab>(initialTab);
  const meta = visibleTabs.find((t) => t.id === tab) ?? visibleTabs[0];

  if (!meta) {
    return (
      <div className="rounded-md border border-border bg-card p-6 text-sm text-muted-foreground">
        You don't have permission to view any Payments section.
      </div>
    );
  }

  return (
    <div className="space-y-4">
      <PageHeader title="Payments" description={meta.description} />

      <div className="sticky top-0 z-20 -mx-4 overflow-x-auto border-b border-border bg-background/95 px-4 py-2 backdrop-blur supports-[backdrop-filter]:bg-background/60 scrollbar-thin">
        <div className="inline-flex min-w-full gap-1">
          {visibleTabs.map((t) => (
            <button
              key={t.id}
              type="button"
              onClick={() => setTab(t.id)}
              className={cn(
                "whitespace-nowrap rounded-md px-4 py-2 text-sm font-medium transition-colors",
                tab === t.id
                  ? "bg-primary/15 text-primary"
                  : "text-muted-foreground hover:bg-muted/50 hover:text-foreground"
              )}
            >
              {t.label}
            </button>
          ))}
        </div>
      </div>

      {meta.id === "settlements" && <SettlementRequestsPanel />}
      {meta.id === "history" && <HistoryPanel />}
      {meta.id === "rejected" && <RejectedPanel />}
    </div>
  );
}
