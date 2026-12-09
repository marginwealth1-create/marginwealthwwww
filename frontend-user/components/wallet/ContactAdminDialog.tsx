"use client";

import { ArrowDownToLine, ArrowUpToLine, MessageCircle } from "lucide-react";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { buildWhatsappUrl, useSupportContacts } from "@/lib/useSupport";
import { cn } from "@/lib/utils";
import { useAuthStore } from "@/stores/authStore";

/**
 * Add funds / Withdraw go through the admin (operator, 9 Dec: "contact to
 * admin show karna hai, bank details show nahi karna"): no company bank,
 * UPI or QR and no withdrawal form here — only the admin's support WhatsApp
 * (admin panel → support settings), with the user's ID pre-filled. No email
 * button (operator, 9 Dec: removed from both Add funds and Withdraw).
 */
export function ContactAdminDialog({
  open,
  onClose,
  purpose,
}: {
  open: boolean;
  onClose: () => void;
  purpose: "deposit" | "withdraw";
}) {
  const { data: support, isLoading } = useSupportContacts();
  const userCode = useAuthStore((s) => s.user?.user_code);
  const deposit = purpose === "deposit";
  const message = `Hi, I want to ${deposit ? "add funds to" : "withdraw funds from"} my account${
    userCode ? ` (ID: ${userCode})` : ""
  }.`;
  const waUrl = buildWhatsappUrl(support?.whatsapp, message);
  const Icon = deposit ? ArrowDownToLine : ArrowUpToLine;

  return (
    <Dialog open={open} onOpenChange={(v) => !v && onClose()}>
      <DialogContent className="max-w-sm">
        <DialogHeader>
          <div className="mb-2 flex size-11 items-center justify-center rounded-xl bg-primary/10 text-primary">
            <Icon className="size-5" />
          </div>
          <DialogTitle>{deposit ? "Add funds" : "Withdraw funds"}</DialogTitle>
          <DialogDescription>
            {deposit
              ? "To add funds to your account, contact your admin."
              : "To withdraw funds from your account, contact your admin."}
            {userCode && (
              <>
                {" "}
                Share your user ID <span className="font-semibold text-foreground">{userCode}</span>.
              </>
            )}
          </DialogDescription>
        </DialogHeader>

        <div className="mt-2 space-y-2">
          {waUrl && (
            <a
              href={waUrl}
              target="_blank"
              rel="noopener noreferrer"
              className={cn(
                "flex h-12 w-full items-center justify-center gap-2 rounded-xl text-sm font-semibold transition-colors",
                "bg-[#25D366] text-white hover:bg-[#25D366]/90",
              )}
            >
              <MessageCircle className="size-4" /> Contact admin on WhatsApp
            </a>
          )}
          {!isLoading && !waUrl && (
            <p className="rounded-xl border border-border bg-muted/40 px-3 py-3 text-center text-sm text-muted-foreground">
              Please contact your admin.
            </p>
          )}
        </div>
      </DialogContent>
    </Dialog>
  );
}
