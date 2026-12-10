import React, { useState } from "react";
import { X, Send } from "lucide-react";
import { usePlant } from "@/context/PlantContext";
import { api } from "@/lib/api";
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";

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
    <div className="fixed inset-y-0 right-0 z-50 w-full max-w-md bg-card border-l border-border shadow-2xl flex flex-col">
      <div className="p-4 border-b border-border flex items-center justify-between">
        <div>
          <h3 className="text-sm font-semibold">Advisory Operations Copilot</h3>
          <p className="text-[11px] text-muted-foreground">
            Optional evidence-grounded explanations (Domo AI with deterministic fallback). Never sets alarms or operates equipment.
          </p>
        </div>
        <Button size="sm" variant="outline" onClick={onClose}>
          <X className="w-3.5 h-3.5" />
        </Button>
      </div>

      <div className="p-3 border-b border-border flex flex-wrap gap-1.5">
        {samples.map((s) => (
          <button
            key={s}
            onClick={() => send(s)}
            className="text-[11px] px-2 py-1 rounded bg-secondary hover:bg-accent text-muted-foreground hover:text-foreground border border-border text-left"
          >
            {s}
          </button>
        ))}
      </div>

      <div className="flex-1 overflow-auto p-4 space-y-3">
        {messages.length === 0 && (
          <div className="text-xs text-muted-foreground text-center py-8 border border-dashed border-border rounded-lg">
            Ask a question grounded in synthetic plant telemetry, incident evidence, and M&V status.
          </div>
        )}
        {messages.map((m, idx) => (
          <div
            key={idx}
            className={`rounded-lg p-3 text-xs ${
              m.role === "user"
                ? "bg-primary/20 border border-primary/30 ml-8"
                : "bg-secondary/70 border border-border mr-4"
            }`}
          >
            <div className="whitespace-pre-wrap leading-relaxed">{m.text}</div>
            {m.source && (
              <div className="mt-2 flex items-center gap-2 text-[10px] text-muted-foreground">
                <Badge variant={m.source === "domo_ai" ? "ok" : "purple"}>{m.source}</Badge>
                {m.citations && m.citations.length > 0 && <span>Citations: {m.citations.join(", ")}</span>}
              </div>
            )}
          </div>
        ))}
        {loading && <div className="text-xs text-muted-foreground">Consulting advisory layer…</div>}
      </div>

      <div className="p-3 border-t border-border flex gap-2">
        <input
          value={input}
          onChange={(e) => setInput(e.target.value)}
          onKeyDown={(e) => e.key === "Enter" && send()}
          placeholder="Ask about impact, priority, or recovery…"
          className="flex-1 bg-background border border-border rounded-md px-3 py-1.5 text-xs focus:outline-none focus:ring-1 focus:ring-primary"
        />
        <Button variant="default" size="sm" onClick={() => send()} disabled={loading}>
          <Send className="w-3.5 h-3.5" /> Ask
        </Button>
      </div>
    </div>
  );
}
