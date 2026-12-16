import React, { useState } from "react";
import { Send, Sparkles } from "lucide-react";
import { usePlant } from "@/context/PlantContext";
import { api } from "@/lib/api";
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import { Drawer } from "@/components/ui/primitives";

export function CopilotDrawer({
  onClose,
  caseId = null,
}: {
  onClose: () => void;
  caseId?: string | null;
}) {
  const { role, plantId } = usePlant();
  const [input, setInput] = useState("");
  const [sessionId, setSessionId] = useState<string | null>(null);
  const [messages, setMessages] = useState<
    Array<{ role: "user" | "assistant"; text: string; source?: string; citations?: string[] }>
  >([]);
  const [loading, setLoading] = useState(false);

  const send = async (q?: string) => {
    const text = (q ?? input).trim();
    if (!text || loading) return;
    setInput("");
    setMessages((m) => [...m, { role: "user", text }]);
    setLoading(true);
    try {
      const res = await api.copilotChat(text, caseId, sessionId, role, plantId);
      setSessionId(res.session_id);
      setMessages((m) => [
        ...m,
        {
          role: "assistant",
          text: res.answer,
          source: res.source,
          citations: res.citations,
        },
      ]);
    } catch (e: any) {
      setMessages((m) => [
        ...m,
        { role: "assistant", text: `Advisory unavailable: ${e.message}`, source: "error" },
      ]);
    } finally {
      setLoading(false);
    }
  };

  const samples = [
    "Why is this incident ranked at its current priority?",
    "Which lines and orders are impacted?",
    "Why are energy savings still pending or rejected?",
  ];

  return (
    <Drawer
      open
      onClose={onClose}
      title="Ask SmartPlant (Advisory)"
      description="Evidence-grounded explanations via Domo AI with deterministic fallback. Never sets alarms or writes to OT/PLC."
    >
      <div className="flex flex-col h-full">
        <div className="p-3.5 border-b border-border bg-panel/60 flex flex-wrap gap-1.5">
          {samples.map((s) => (
            <button
              key={s}
              type="button"
              onClick={() => send(s)}
              className="text-[11px] px-2.5 py-1.5 rounded-lg bg-surface hover:bg-selected text-muted-foreground hover:text-primary border border-border text-left transition-colors"
            >
              {s}
            </button>
          ))}
        </div>

        <div className="flex-1 overflow-auto p-4 space-y-3">
          {messages.length === 0 && (
            <div className="text-xs text-muted-foreground text-center py-8 px-4 border border-dashed border-border rounded-xl bg-panel/40 space-y-1.5">
              <Sparkles className="w-5 h-5 text-ai mx-auto" />
              <div className="font-semibold text-foreground">Evidence-grounded assistant ready</div>
              <p>
                Ask about priority ranking, affected production orders, staffing eligibility, or M&amp;V verification blockers for {plantId}.
              </p>
            </div>
          )}
          {messages.map((m, idx) => (
            <div
              key={idx}
              className={`rounded-xl p-3 text-xs ${
                m.role === "user"
                  ? "bg-selected border border-primary/25 ml-8 text-foreground"
                  : "bg-panel border border-border mr-4 text-foreground"
              }`}
            >
              <div className="whitespace-pre-wrap leading-relaxed">{m.text}</div>
              {m.source && (
                <div className="mt-2 flex flex-wrap items-center gap-2 text-[10px] text-muted-foreground">
                  <Badge variant={m.source === "domo_ai" ? "ok" : m.source === "error" ? "bad" : "purple"}>
                    {m.source}
                  </Badge>
                  {m.citations && m.citations.length > 0 && (
                    <span>Citations: {m.citations.join(", ")}</span>
                  )}
                </div>
              )}
            </div>
          ))}
          {loading && (
            <div className="text-xs text-muted-foreground flex items-center gap-1.5">
              <Sparkles className="w-3.5 h-3.5 text-ai animate-pulse" />
              <span>Consulting advisory layer…</span>
            </div>
          )}
        </div>

        <div className="p-3.5 border-t border-border bg-panel/60 flex gap-2">
          <input
            value={input}
            onChange={(e) => setInput(e.target.value)}
            onKeyDown={(e) => e.key === "Enter" && send()}
            placeholder="Ask about impact, priority, or recovery…"
            aria-label="Ask SmartPlant"
            className="flex-1 h-9 bg-input border border-border rounded-[10px] px-3 text-xs text-foreground placeholder:text-muted-foreground focus:outline-none focus:ring-2 focus:ring-ring"
          />
          <Button variant="ai" size="sm" onClick={() => send()} disabled={loading}>
            <Send className="w-3.5 h-3.5" /> Ask
          </Button>
        </div>
      </div>
    </Drawer>
  );
}
