"use client";

import Link from "next/link";
import { useParams } from "next/navigation";
import { Fragment, useEffect, useMemo, useRef, useState } from "react";

import type { Artifact, SandboxExecuteResponse } from "@atoms/shared";

import { AppTopNav } from "@/components/top-nav";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { CodeEditor } from "@/components/code-editor";
import {
  useRun,
  useRunArtifact,
  useRunArtifacts,
  useRunCheckpoints,
  useRunEvents,
  useSandboxExecute,
  useSubmitPlanReview,
} from "@/lib/runs";

type StreamEvent = {
  seq: number;
  type: string;
  message: string;
  data?: unknown;
  created_at: string;
};

type ReviewTodoItem = {
  type?: string;
  priority?: string;
  file?: string;
  line_hint?: string;
  requirement?: string;
  task?: string;
  status?: string;
};
type TodoFilter = "all" | "blocker_major" | "plan" | "minor";

type NodeCheckpoint = {
  seq: number;
  node: string;
  created_at: string;
  state: unknown;
};

type SessionNodeItem = {
  node: string;
  index: number;
  status: "running" | "done" | "pending";
  outputs: string[];
  latestOutput: string;
  previewLine: string;
  checkpoint: NodeCheckpoint | null;
};

type SessionRoleKey = "planner" | "engineer" | "reviewer" | "orchestration" | "other";

type SessionRoleGroup = {
  key: SessionRoleKey;
  label: string;
  items: SessionNodeItem[];
  total: number;
  done: number;
  running: number;
};

function fmtTime(iso: string) {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleTimeString([], {
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

function extFromMime(mime: string) {
  const t = mime.split("/").pop() || "txt";
  if (t === "json") return "json";
  if (t.includes("javascript")) return "js";
  if (t.includes("typescript")) return "ts";
  if (t.includes("html")) return "html";
  if (t.includes("css")) return "css";
  if (t.includes("markdown")) return "md";
  return "txt";
}

function titleForNode(node: string) {
  const map: Record<string, string> = {
    init: "初始化",
    rule_node: "规则裁决",
    plan_planner: "计划",
    plan_gate: "计划审核",
    plan_apply: "计划应用",
    plan_revise_team: "重新规划",
    team_router: "路由",
    team_lead: "团队领导",
    seo_expert: "SEO 专家",
    product_manager: "产品经理",
    architect: "架构师",
    task_view: "任务视图",
    engineer: "工程师",
    engineer_anchor_core: "工程师-锚点1",
    engineer_anchor_feature: "工程师-锚点2",
    engineer_anchor_integrate: "工程师-锚点3",
    engineer_solo: "工程师",
    reviewer: "审查者",
    reviewer_solo: "审查者",
    data_analyst: "数据分析师",
    deep_researcher: "深度研究员",
    team_finalize: "汇总",
  };
  return map[node] ?? node;
}

function sessionRoleKeyForNode(node: string): SessionRoleKey {
  const n = (node || "").trim();
  const planner = new Set(["plan_planner", "plan_gate", "plan_apply", "plan_revise_team", "architect", "task_view"]);
  const engineer = new Set(["engineer", "engineer_solo", "engineer_anchor_core", "engineer_anchor_feature", "engineer_anchor_integrate"]);
  const reviewer = new Set(["reviewer", "reviewer_solo"]);
  const orchestration = new Set(["init", "rule_node", "team_router", "team_lead", "seo_expert", "product_manager", "data_analyst", "deep_researcher", "team_finalize"]);
  if (planner.has(n)) return "planner";
  if (engineer.has(n)) return "engineer";
  if (reviewer.has(n)) return "reviewer";
  if (orchestration.has(n)) return "orchestration";
  return "other";
}

function sessionRoleLabel(key: SessionRoleKey) {
  if (key === "planner") return "规划助手";
  if (key === "engineer") return "工程助手";
  if (key === "reviewer") return "审查助手";
  if (key === "orchestration") return "协同助手";
  return "其他助手";
}

function nodeStatusText(status: SessionNodeItem["status"]) {
  if (status === "running") return "running";
  if (status === "done") return "done";
  return "pending";
}

function nodeStatusBadgeClass(status: SessionNodeItem["status"]) {
  if (status === "running") {
    return "rounded-full bg-foreground px-2 py-0.5 text-[10px] font-medium text-background";
  }
  if (status === "done") {
    return "rounded-full border bg-background px-2 py-0.5 text-[10px] font-medium";
  }
  return "rounded-full border bg-muted/30 px-2 py-0.5 text-[10px] font-medium text-muted-foreground";
}

function nodeStatusDotClass(status: SessionNodeItem["status"]) {
  if (status === "running") return "inline-flex h-2.5 w-2.5 rounded-full bg-emerald-500";
  if (status === "done") return "inline-flex h-2.5 w-2.5 rounded-full bg-foreground";
  return "inline-flex h-2.5 w-2.5 rounded-full bg-muted-foreground/40";
}

function mimeFromPath(p: string) {
  const n = p.toLowerCase();
  if (n.endsWith(".json")) return "application/json";
  if (n.endsWith(".html")) return "text/html";
  if (n.endsWith(".css")) return "text/css";
  if (n.endsWith(".ts") || n.endsWith(".tsx") || n.endsWith(".js") || n.endsWith(".jsx")) return "text/plain";
  if (n.endsWith(".md")) return "text/markdown";
  return "text/plain";
}

function isMetaArtifact(a: Artifact) {
  return (
    a.name === "final_output.json" ||
    a.name === "files_manifest.json" ||
    a.name === "plan_review.json" ||
    a.name === "plan_review_action.json" ||
    a.name === "task_anchor_plan.json"
  );
}

function normalizeNewlines(text: string) {
  return (text || "").replace(/\r\n/g, "\n");
}

function LineNumberedCode({ value }: { value: string }) {
  const content = useMemo(() => normalizeNewlines(value), [value]);
  const lines = useMemo(() => content.split("\n"), [content]);
  const maxLines = 5000;
  const shown = lines.length > maxLines ? lines.slice(0, maxLines) : lines;
  const numbers = useMemo(
    () => shown.map((_, i) => String(i + 1)).join("\n"),
    [shown],
  );
  const body = useMemo(() => shown.join("\n"), [shown]);

  return (
    <div className="relative h-full overflow-auto rounded-xl border bg-muted/10">
      <div className="flex min-w-max font-mono text-[12px] leading-5">
        <pre className="select-none border-r bg-muted/20 px-4 py-3 text-right text-muted-foreground">
          {numbers}
        </pre>
        <pre className="px-4 py-3 text-foreground">{body || "\n"}</pre>
      </div>
      {lines.length > maxLines ? (
        <div className="sticky bottom-0 border-t bg-background/90 px-4 py-2 text-xs text-muted-foreground backdrop-blur">
          文件过大，仅展示前 {maxLines} 行（共 {lines.length} 行）。
        </div>
      ) : null}
    </div>
  );
}

type FileTreeDir = {
  kind: "dir";
  name: string;
  path: string;
  children: Array<FileTreeDir | FileTreeFile>;
};

type FileTreeFile = {
  kind: "file";
  name: string;
  path: string;
  artifact: Artifact;
};

function buildFileTree(artifacts: Artifact[]) {
  type MutableDir = {
    name: string;
    path: string;
    dirs: Map<string, MutableDir>;
    files: Map<string, FileTreeFile>;
  };

  const root: MutableDir = {
    name: "",
    path: "",
    dirs: new Map(),
    files: new Map(),
  };

  for (const a of artifacts) {
    const parts = String(a.name || "")
      .replaceAll("\\", "/")
      .split("/")
      .filter(Boolean);
    if (parts.length === 0) continue;

    let cur = root;
    for (let i = 0; i < parts.length; i += 1) {
      const part = parts[i];
      const isLast = i === parts.length - 1;
      const nextPath = cur.path ? `${cur.path}/${part}` : part;
      if (isLast) {
        cur.files.set(nextPath.toLowerCase(), {
          kind: "file",
          name: part,
          path: nextPath,
          artifact: a,
        });
      } else {
        const key = nextPath.toLowerCase();
        const next = cur.dirs.get(key) ?? {
          name: part,
          path: nextPath,
          dirs: new Map(),
          files: new Map(),
        };
        cur.dirs.set(key, next);
        cur = next;
      }
    }
  }

  function toDir(d: MutableDir): FileTreeDir {
    const children: Array<FileTreeDir | FileTreeFile> = [];
    const dirs = [...d.dirs.values()].sort((a, b) => a.name.localeCompare(b.name));
    const files = [...d.files.values()].sort((a, b) => a.name.localeCompare(b.name));
    for (const x of dirs) children.push(toDir(x));
    for (const x of files) children.push(x);
    return { kind: "dir", name: d.name, path: d.path, children };
  }

  return toDir(root);
}

export default function RunDetailPage() {
  const params = useParams<{ id: string | string[] }>();
  const runId = Array.isArray(params?.id) ? params.id[0] : params?.id || "";
  const run = useRun(runId);
  const arts = useRunArtifacts(runId, run.data?.status);

  const [streamEvents, setStreamEvents] = useState<StreamEvent[]>([]);
  const [done, setDone] = useState<string | null>(null);
  const [selectedArtifactId, setSelectedArtifactId] = useState<string>("");
  const [openTabs, setOpenTabs] = useState<string[]>([]);
  const [copied, setCopied] = useState(false);
  const nodeListRef = useRef<HTMLDivElement | null>(null);
  const [openNode, setOpenNode] = useState<string>("");
  const [openRoleGroup, setOpenRoleGroup] = useState<SessionRoleKey | "">("");
  const [autoFollow, setAutoFollow] = useState(true);
  const [showMeta, setShowMeta] = useState(false);
  const [fileQuery, setFileQuery] = useState("");
  const [openDirs, setOpenDirs] = useState<Record<string, boolean>>({});

  const polledEvents = useRunEvents(runId);
  const checkpoints = useRunCheckpoints(runId);
  const [ctlPending, setCtlPending] = useState(false);
  const sandboxExec = useSandboxExecute(runId);
  const [interpLang, setInterpLang] = useState("python");
  const [interpTimeout, setInterpTimeout] = useState(8);
  const [interpCode, setInterpCode] = useState("");
  const [interpStdin, setInterpStdin] = useState("");
  const [interpResult, setInterpResult] = useState<SandboxExecuteResponse | null>(null);
  const [interpError, setInterpError] = useState("");
  const [todoFilter, setTodoFilter] = useState<TodoFilter>("all");
  const [todoCopied, setTodoCopied] = useState(false);
  const submitPlanReview = useSubmitPlanReview(runId);
  const [planFeedback, setPlanFeedback] = useState("");
  const [planReviewError, setPlanReviewError] = useState("");
  const [planReviewCopied, setPlanReviewCopied] = useState(false);

  useEffect(() => {
    if (!runId) return;
    setStreamEvents([]);
    setDone(null);
    setOpenNode("");
    setOpenRoleGroup("");
    setSelectedLivePath("");

    const es = new EventSource(`/api/runs/${runId}/stream`);
    es.addEventListener("run_event", (evt) => {
      try {
        const data = JSON.parse((evt as MessageEvent).data) as StreamEvent;
        setStreamEvents((prev) => {
          if (prev.some((e) => e.seq === data.seq)) return prev;
          return [...prev, data].sort((a, b) => a.seq - b.seq);
        });
      } catch {
        // ignore
      }
    });
    es.addEventListener("done", (evt) => {
      try {
        const data = JSON.parse((evt as MessageEvent).data) as { status?: string };
        setDone(data.status || "done");
      } catch {
        setDone("done");
      } finally {
        es.close();
      }
    });
    es.onerror = () => {
      es.close();
    };

    return () => {
      es.close();
    };
  }, [runId]);

  useEffect(() => {
    const el = nodeListRef.current;
    if (!el) return;
    if (!autoFollow) return;
    el.scrollTop = el.scrollHeight;
  }, [autoFollow, streamEvents.length, checkpoints.data?.checkpoints.length]);

  const allArtifacts = useMemo(() => arts.data?.artifacts ?? [], [arts.data?.artifacts]);
  const planReviewArtifact = useMemo(() => {
    for (let i = allArtifacts.length - 1; i >= 0; i -= 1) {
      const a = allArtifacts[i];
      if (a && a.name === "plan_review.json") return a;
    }
    return null;
  }, [allArtifacts]);
  const planReviewDetail = useRunArtifact(runId, planReviewArtifact?.id ?? "");
  const codeArtifacts = useMemo(() => {
    const q = fileQuery.trim().toLowerCase();
    const list = allArtifacts.filter((a) => !isMetaArtifact(a));
    const filtered = q ? list.filter((a) => a.name.toLowerCase().includes(q)) : list;

    function rank(a: Artifact) {
      const n = a.name.toLowerCase();
      if (n === "index.html") return 0;
      if (n === "app.js") return 1;
      if (n === "style.css") return 2;
      return 10;
    }

    return [...filtered].sort((a, b) => {
      const ra = rank(a);
      const rb = rank(b);
      if (ra !== rb) return ra - rb;
      return a.name.localeCompare(b.name);
    });
  }, [allArtifacts, fileQuery]);

  const metaArtifacts = useMemo(() => {
    const q = fileQuery.trim().toLowerCase();
    const list = allArtifacts.filter(isMetaArtifact);
    const filtered = q ? list.filter((a) => a.name.toLowerCase().includes(q)) : list;
    return [...filtered].sort((a, b) => a.name.localeCompare(b.name));
  }, [allArtifacts, fileQuery]);

  useEffect(() => {
    if (selectedArtifactId) return;
    if (codeArtifacts.length > 0) {
      setSelectedArtifactId(codeArtifacts[0].id);
      return;
    }
    if (metaArtifacts.length > 0) setSelectedArtifactId(metaArtifacts[0].id);
  }, [codeArtifacts, metaArtifacts, selectedArtifactId]);

  useEffect(() => {
    if (!selectedArtifactId) return;
    setOpenTabs((prev) => (prev.includes(selectedArtifactId) ? prev : [...prev, selectedArtifactId]));
  }, [selectedArtifactId]);

  const selected = useMemo(() => {
    return allArtifacts.find((a) => a.id === selectedArtifactId) ?? null;
  }, [allArtifacts, selectedArtifactId]);

  const artifactDetail = useRunArtifact(runId, selectedArtifactId);

  const visibleEvents: StreamEvent[] = useMemo(() => {
    if (streamEvents.length > 0) return streamEvents;
    return (
      polledEvents.data?.events.map((e) => ({
        seq: e.seq,
        type: e.type,
        message: e.message,
        data: e.data,
        created_at: e.created_at,
      })) ?? []
    );
  }, [polledEvents.data?.events, streamEvents]);

  const planReviewText = useMemo(() => {
    const j = planReviewDetail.data?.content_json ?? null;
    if (j) return JSON.stringify(j, null, 2);
    const t = planReviewDetail.data?.content_text ?? "";
    return t || "";
  }, [planReviewDetail.data?.content_json, planReviewDetail.data?.content_text]);

  const checkpointList = useMemo(
    () => checkpoints.data?.checkpoints ?? [],
    [checkpoints.data?.checkpoints],
  );

  const reviewTodos = useMemo(() => {
    for (let i = checkpointList.length - 1; i >= 0; i -= 1) {
      const st = checkpointList[i]?.state as unknown;
      if (!st || typeof st !== "object") continue;
      const review = (st as { review?: unknown }).review;
      if (!review || typeof review !== "object") continue;
      const items = (review as { todo_items?: unknown }).todo_items;
      if (!Array.isArray(items) || items.length === 0) continue;
      const out: ReviewTodoItem[] = [];
      for (const it of items) {
        if (!it || typeof it !== "object") continue;
        out.push({
          type: String((it as { type?: unknown }).type ?? ""),
          priority: String((it as { priority?: unknown }).priority ?? ""),
          file: String((it as { file?: unknown }).file ?? ""),
          line_hint: String((it as { line_hint?: unknown }).line_hint ?? ""),
          requirement: String((it as { requirement?: unknown }).requirement ?? ""),
          task: String((it as { task?: unknown }).task ?? ""),
          status: String((it as { status?: unknown }).status ?? ""),
        });
      }
      if (out.length > 0) return out;
    }
    return [] as ReviewTodoItem[];
  }, [checkpointList]);

  const filteredReviewTodos = useMemo(() => {
    function isBlockerMajor(it: ReviewTodoItem) {
      const p = (it.priority || "").toLowerCase();
      return p === "blocker" || p === "major";
    }
    function isMinor(it: ReviewTodoItem) {
      const p = (it.priority || "").toLowerCase();
      return p === "minor";
    }
    function rank(it: ReviewTodoItem) {
      const p = (it.priority || "").toLowerCase();
      if (p === "blocker") return 0;
      if (p === "major") return 1;
      if (p === "minor") return 2;
      if (p === "nit") return 3;
      return 4;
    }
    const list = [...reviewTodos];
    const filtered = list.filter((it) => {
      if (todoFilter === "all") return true;
      if (todoFilter === "blocker_major") return isBlockerMajor(it);
      if (todoFilter === "plan") return it.type === "plan";
      if (todoFilter === "minor") return isMinor(it);
      return true;
    });
    filtered.sort((a, b) => rank(a) - rank(b));
    return filtered;
  }, [reviewTodos, todoFilter]);

  const todoFixPrompt = useMemo(() => {
    const items = filteredReviewTodos.slice(0, 30);
    const lines = items.map((it, idx) => {
      const pri = (it.priority || "minor").toLowerCase();
      const kind = it.type === "plan" ? "plan" : "issue";
      const where = it.type === "issue" ? `${it.file || "-"} ${it.line_hint ? `(${it.line_hint})` : ""}`.trim() : "";
      const req = it.type === "plan" && it.requirement ? ` requirement=${it.requirement}` : "";
      return `${idx + 1}. [${pri}] ${kind}${where ? ` @ ${where}` : ""}${req}\n${it.task || "Pending action"}`;
    });
    return [
      "请根据以下 Reviewer TODO 修复代码，必须满足用户计划要求。",
      "",
      "用户原始需求：",
      run.data?.input || "",
      "",
      "待修复列表：",
      ...lines,
      "",
      "输出要求：",
      "1) 优先解决 blocker/major 和 plan 缺口。",
      "2) 不引入无关改动。",
      "3) 给出修改后的完整文件内容。",
    ].join("\n");
  }, [filteredReviewTodos, run.data?.input]);

  const liveFiles = useMemo(() => {
    for (let i = checkpointList.length - 1; i >= 0; i -= 1) {
      const st = checkpointList[i]?.state as unknown;
      if (!st || typeof st !== "object") continue;
      const files = (st as { files?: unknown }).files;
      if (!Array.isArray(files) || files.length === 0) continue;
      const out: Array<{ path: string; content: string }> = [];
      for (const f of files) {
        if (!f || typeof f !== "object") continue;
        const path = String((f as { path?: unknown }).path ?? "").trim();
        const content = String((f as { content?: unknown }).content ?? "");
        if (!path) continue;
        out.push({ path, content });
      }
      if (out.length > 0) return out;
    }
    return [];
  }, [checkpointList]);

  const [selectedLivePath, setSelectedLivePath] = useState<string>("");

  useEffect(() => {
    if (selectedArtifactId) return;
    if (liveFiles.length > 0 && !selectedLivePath) {
      setSelectedLivePath(liveFiles[0].path);
    }
  }, [liveFiles, selectedArtifactId, selectedLivePath]);

  const selectedText = useMemo(() => {
    const live = liveFiles.find((f) => f.path === selectedLivePath) ?? null;
    if (live) return live.content;
    if (artifactDetail.data?.content_text) return artifactDetail.data.content_text;
    if (artifactDetail.data?.content_json) {
      return JSON.stringify(artifactDetail.data.content_json, null, 2);
    }
    return "";
  }, [artifactDetail.data?.content_json, artifactDetail.data?.content_text, liveFiles, selectedLivePath]);

  useEffect(() => {
    if (!selectedText) return;
    setInterpCode(selectedText);
  }, [selectedText, selectedArtifactId, selectedLivePath]);

  const nodes = useMemo(() => {
    const order: string[] = [];
    const seen = new Set<string>();
    for (const cp of checkpointList) {
      if (!seen.has(cp.node)) {
        seen.add(cp.node);
        order.push(cp.node);
      }
    }
    return order;
  }, [checkpointList]);

  const currentNode = useMemo(() => {
    const last = checkpointList.length > 0 ? checkpointList[checkpointList.length - 1] : null;
    return last?.node ?? "";
  }, [checkpointList]);

  const planReviewPending = useMemo(() => {
    if (run.data?.status !== "paused") return false;
    let lastReq = -1;
    let lastSub = -1;
    for (const e of visibleEvents) {
      if (e.type === "plan.review.required") lastReq = Math.max(lastReq, e.seq);
      if (e.type === "plan.review.submitted") lastSub = Math.max(lastSub, e.seq);
    }
    return lastReq >= 0 && lastReq > lastSub;
  }, [run.data?.status, visibleEvents]);

  useEffect(() => {
    if (!currentNode) return;
    setOpenNode((prev) => prev || currentNode);
  }, [currentNode]);

  useEffect(() => {
    if (nodes.length === 0) return;
    if (openNode && nodes.includes(openNode)) return;
    if (currentNode && nodes.includes(currentNode)) {
      setOpenNode(currentNode);
      return;
    }
    const fallback = nodes[nodes.length - 1] || nodes[0] || "";
    if (fallback) setOpenNode(fallback);
  }, [nodes, openNode, currentNode]);

  const completedNodes = useMemo(() => {
    const s = new Set<string>();
    for (const e of visibleEvents) {
      if (e.type !== "node.completed") continue;
      const n =
        e.data && typeof e.data === "object" && "node" in e.data
          ? String((e.data as { node?: unknown }).node ?? "")
          : "";
      if (n) s.add(n);
    }
    return s;
  }, [visibleEvents]);

  const outputsByRole = useMemo(() => {
    const out = new Map<string, string[]>();
    for (const e of visibleEvents) {
      if (e.type !== "agent.output") continue;
      const role =
        e.data && typeof e.data === "object" && "role" in e.data
          ? String((e.data as { role?: unknown }).role ?? "")
          : e.message;
      const text =
        e.data && typeof e.data === "object" && "text" in e.data
          ? String((e.data as { text?: unknown }).text ?? "")
          : "";
      if (!role || !text) continue;
      const arr = out.get(role) ?? [];
      arr.push(text);
      out.set(role, arr);
    }
    return out;
  }, [visibleEvents]);

  const deltasByRole = useMemo(() => {
    const out = new Map<string, string>();
    for (const e of visibleEvents) {
      if (e.type !== "agent.delta") continue;
      const role =
        e.data && typeof e.data === "object" && "role" in e.data
          ? String((e.data as { role?: unknown }).role ?? "")
          : e.message;
      const delta =
        e.data && typeof e.data === "object" && "delta" in e.data
          ? String((e.data as { delta?: unknown }).delta ?? "")
          : "";
      if (!role || !delta) continue;
      out.set(role, (out.get(role) ?? "") + delta);
    }
    return out;
  }, [visibleEvents]);

  function outputsForNode(node: string) {
    if (outputsByRole.has(node)) return outputsByRole.get(node) ?? [];
    if (node === "engineer_solo") return outputsByRole.get("engineer") ?? [];
    // When no finalized output is available yet, show live deltas (streaming tokens).
    const role = node === "engineer_solo" ? "engineer" : node;
    const delta = deltasByRole.get(role) ?? "";
    if (delta) return [delta];
    return [];
  }

  function latestCheckpointForNode(node: string) {
    for (let i = checkpointList.length - 1; i >= 0; i -= 1) {
      const cp = checkpointList[i];
      if (cp.node === node) return cp as NodeCheckpoint;
    }
    return null;
  }

  const sessionTimeline = useMemo<SessionNodeItem[]>(() => {
    return nodes.map((node, index) => {
      const completed = completedNodes.has(node);
      const running = !completed && node === currentNode && run.data?.status === "running";
      const outputs = outputsForNode(node);
      const checkpoint = latestCheckpointForNode(node);
      const latestOutput = outputs.length > 0 ? String(outputs[outputs.length - 1] || "").trim() : "";
      const previewLine = latestOutput
        ? latestOutput.split("\n")[0].slice(0, 180)
        : checkpoint
          ? `checkpoint #${checkpoint.seq} · ${fmtTime(checkpoint.created_at)}`
          : "waiting…";
      return {
        node,
        index,
        status: running ? "running" : completed ? "done" : "pending",
        outputs,
        latestOutput,
        previewLine,
        checkpoint,
      };
    });
  }, [nodes, completedNodes, currentNode, run.data?.status, outputsByRole, deltasByRole, checkpointList]);

  const focusedSessionNode = useMemo<SessionNodeItem | null>(() => {
    if (sessionTimeline.length === 0) return null;
    if (openNode) {
      const selected = sessionTimeline.find((item) => item.node === openNode);
      if (selected) return selected;
    }
    const active = sessionTimeline.find((item) => item.node === currentNode);
    return active ?? sessionTimeline[sessionTimeline.length - 1] ?? sessionTimeline[0];
  }, [sessionTimeline, openNode, currentNode]);

  const sessionRoleGroups = useMemo<SessionRoleGroup[]>(() => {
    const byRole = new Map<SessionRoleKey, SessionNodeItem[]>();
    for (const item of sessionTimeline) {
      const key = sessionRoleKeyForNode(item.node);
      const arr = byRole.get(key) ?? [];
      arr.push(item);
      byRole.set(key, arr);
    }

    const order: SessionRoleKey[] = ["planner", "engineer", "reviewer", "orchestration", "other"];
    const groups: SessionRoleGroup[] = [];
    for (const key of order) {
      const items = byRole.get(key) ?? [];
      if (items.length === 0) continue;
      let done = 0;
      let running = 0;
      for (const it of items) {
        if (it.status === "done") done += 1;
        if (it.status === "running") running += 1;
      }
      groups.push({
        key,
        label: sessionRoleLabel(key),
        items,
        total: items.length,
        done,
        running,
      });
    }
    return groups;
  }, [sessionTimeline]);

  useEffect(() => {
    if (sessionRoleGroups.length === 0) return;
    if (openRoleGroup && sessionRoleGroups.some((group) => group.key === openRoleGroup)) return;
    const focusedKey = focusedSessionNode ? sessionRoleKeyForNode(focusedSessionNode.node) : null;
    if (focusedKey && sessionRoleGroups.some((group) => group.key === focusedKey)) {
      setOpenRoleGroup(focusedKey);
      return;
    }
    const first = sessionRoleGroups[0];
    if (first) setOpenRoleGroup(first.key);
  }, [sessionRoleGroups, openRoleGroup, focusedSessionNode]);

  const activeSessionRoleGroup = useMemo<SessionRoleGroup | null>(() => {
    if (sessionRoleGroups.length === 0) return null;
    if (openRoleGroup) {
      const found = sessionRoleGroups.find((group) => group.key === openRoleGroup);
      if (found) return found;
    }
    return sessionRoleGroups[0] ?? null;
  }, [sessionRoleGroups, openRoleGroup]);

  const assistantSessionDigest = useMemo(() => {
    const lines: string[] = [];
    for (const item of sessionTimeline) {
      if (!item.latestOutput) continue;
      lines.push(`【${titleForNode(item.node)}】`);
      lines.push(item.latestOutput);
      lines.push("");
    }
    return lines.join("\n").trim();
  }, [sessionTimeline]);

  async function rerunFromNode(node: string) {
    setCtlPending(true);
    try {
      const res = await fetch(`/api/runs/${runId}/rerun?node=${encodeURIComponent(node)}&goto=${encodeURIComponent(node)}`, {
        method: "POST",
        credentials: "include",
      });
      if (!res.ok) return;
      const data = (await res.json()) as { id?: string };
      if (data?.id) window.location.href = `/app/runs/${data.id}`;
    } finally {
      setCtlPending(false);
    }
  }

  const tree = useMemo(() => buildFileTree(codeArtifacts), [codeArtifacts]);

  function toggleDir(path: string) {
    setOpenDirs((prev) => ({ ...prev, [path]: !prev[path] }));
  }

  function isDirOpen(path: string) {
    return openDirs[path] ?? path.split("/").length <= 1;
  }

  const openArtifacts: Artifact[] = useMemo(() => {
    const byId = new Map(allArtifacts.map((a) => [a.id, a] as const));
    const out: Artifact[] = [];
    for (const id of openTabs) {
      const a = byId.get(id);
      if (a) out.push(a);
    }
    return out;
  }, [allArtifacts, openTabs]);

  function renderTreeNode(node: FileTreeDir | FileTreeFile, depth: number) {
    if (node.kind === "file") {
      const active = node.artifact.id === selectedArtifactId;
      return (
        <button
          key={node.path}
          type="button"
          onClick={() => setSelectedArtifactId(node.artifact.id)}
          className={
            active
              ? "flex w-full items-center gap-2 rounded-lg bg-foreground px-2 py-1.5 text-left text-xs text-background"
              : "flex w-full items-center gap-2 rounded-lg px-2 py-1.5 text-left text-xs hover:bg-muted/40"
          }
          style={{ paddingLeft: 8 + depth * 14 }}
          title={node.path}
        >
          <span className="truncate">{node.name}</span>
          <span className="ml-auto text-[10px] opacity-70">
            {node.artifact.mime_type.split("/").pop()}
          </span>
        </button>
      );
    }

    const open = isDirOpen(node.path);
    return (
      <Fragment key={node.path || "__root"}>
        {node.name ? (
          <button
            type="button"
            onClick={() => toggleDir(node.path)}
            className="flex w-full items-center gap-2 rounded-lg px-2 py-1.5 text-left text-xs hover:bg-muted/40"
            style={{ paddingLeft: 8 + depth * 14 }}
            title={node.path}
          >
            <span className="inline-flex w-4 select-none justify-center text-muted-foreground">
              {open ? "▾" : "▸"}
            </span>
            <span className="truncate font-medium">{node.name}</span>
          </button>
        ) : null}
        {open
          ? node.children.map((c) => renderTreeNode(c, depth + (node.name ? 1 : 0)))
          : null}
      </Fragment>
    );
  }

  return (
    <div>
      <header className="border-b">
        <div className="mx-auto flex h-16 max-w-[1480px] items-center justify-between px-4">
          <Link href="/app" className="text-lg font-semibold tracking-tight">
            Atoms
          </Link>
          <AppTopNav />
        </div>
      </header>

      <main className="mx-auto max-w-[1480px] px-4 py-6">
        <div className="flex flex-col gap-2 md:flex-row md:items-end md:justify-between">
          <div>
            <Link href="/app/runs" className="text-sm underline">
              Back to Runs
            </Link>
            <div className="mt-3">
              {run.isLoading ? (
                <Skeleton className="h-10 w-96" />
              ) : (
                <h1 className="text-2xl font-semibold tracking-tight">{run.data?.input}</h1>
              )}
              <div className="mt-2 text-sm text-muted-foreground">
                Status: {run.data?.status || "…"}
                {done ? <span className="ml-2">({done})</span> : null}
              </div>
            </div>
          </div>
          <div className="flex items-center gap-2">
            <Button
              variant="secondary"
              disabled={ctlPending || run.isLoading}
              onClick={() => {
                const q = encodeURIComponent(run.data?.input ?? "");
                if (!q) return;
                window.location.href = `/app?prompt=${q}`;
              }}
            >
              Re-run
            </Button>
            {run.data?.status === "running" ? (
              <Button
                variant="secondary"
                disabled={ctlPending}
                onClick={async () => {
                  setCtlPending(true);
                  try {
                    await fetch(`/api/runs/${runId}/pause`, { method: "POST", credentials: "include" });
                  } finally {
                    setCtlPending(false);
                  }
                }}
              >
                Pause
              </Button>
            ) : null}
            {run.data?.status === "paused" && !planReviewPending ? (
              <Button
                variant="secondary"
                disabled={ctlPending}
                onClick={async () => {
                  setCtlPending(true);
                  try {
                    await fetch(`/api/runs/${runId}/resume`, { method: "POST", credentials: "include" });
                  } finally {
                    setCtlPending(false);
                  }
                }}
              >
                Resume
              </Button>
            ) : null}
            {run.data?.status === "queued" || run.data?.status === "running" || run.data?.status === "paused" ? (
              <Button
                variant="destructive"
                disabled={ctlPending}
                onClick={async () => {
                  setCtlPending(true);
                  try {
                    await fetch(`/api/runs/${runId}/cancel`, { method: "POST", credentials: "include" });
                  } finally {
                    setCtlPending(false);
                  }
                }}
              >
                Cancel
              </Button>
            ) : null}
          </div>
        </div>

        {planReviewPending ? (
          <div className="mt-4 rounded-2xl border border-indigo-200 bg-indigo-50 p-4">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="text-sm font-semibold">计划审核</div>
              <div className="flex items-center gap-2">
                <Button
                  variant="secondary"
                  className="h-7 px-2 text-[11px]"
                  disabled={!planReviewText}
                  onClick={async () => {
                    try {
                      await navigator.clipboard.writeText(planReviewText);
                      setPlanReviewCopied(true);
                      window.setTimeout(() => setPlanReviewCopied(false), 1000);
                    } catch {
                      // ignore
                    }
                  }}
                >
                  {planReviewCopied ? "Copied" : "Copy Plan"}
                </Button>
              </div>
            </div>

            <div className="mt-2 text-xs text-muted-foreground">
              当前 Run 已暂停，等待你审核计划并提交修改意见（选择“需要修改”会先重新规划，再次暂停供你复审）。
            </div>

            <details className="mt-3 rounded-xl border bg-background p-3">
              <summary className="cursor-pointer text-xs font-semibold text-muted-foreground">
                查看计划（plan_review.json）
              </summary>
              <div className="mt-3 h-64">
                <LineNumberedCode value={planReviewText || (planReviewDetail.isLoading ? "Loading…" : "No plan found.")} />
              </div>
            </details>

            <div className="mt-3">
              <div className="text-xs font-semibold text-muted-foreground">
                你的修改意见（可选；选择“需要修改”时必填）
              </div>
              <textarea
                className="mt-2 min-h-24 w-full resize-y rounded-xl border bg-background p-3 text-sm outline-none focus:ring-2 focus:ring-foreground/20"
                placeholder="例如：补充验收标准、调整步骤优先级、限制依赖、明确输出文件结构、补充边界条件…"
                value={planFeedback}
                onChange={(e) => setPlanFeedback(e.target.value)}
              />
            </div>

            {planReviewError ? (
              <div className="mt-3 text-sm text-destructive">{planReviewError}</div>
            ) : null}

            <div className="mt-3 flex flex-wrap items-center gap-2">
              <Button
                variant="secondary"
                disabled={submitPlanReview.isPending}
                onClick={async () => {
                  setPlanReviewError("");
                  try {
                    await submitPlanReview.mutateAsync({
                      approved: true,
                      feedback: planFeedback.trim() ? planFeedback : null,
                    });
                    setPlanFeedback("");
                  } catch (err) {
                    const e = err as { body?: { detail?: string } };
                    setPlanReviewError(e?.body?.detail || "Submit plan review failed");
                  }
                }}
              >
                通过并继续
              </Button>
              <Button
                variant="secondary"
                disabled={submitPlanReview.isPending || planFeedback.trim().length === 0}
                onClick={async () => {
                  setPlanReviewError("");
                  try {
                    await submitPlanReview.mutateAsync({
                      approved: false,
                      feedback: planFeedback.trim() ? planFeedback : null,
                    });
                    setPlanFeedback("");
                  } catch (err) {
                    const e = err as { body?: { detail?: string } };
                    setPlanReviewError(e?.body?.detail || "Submit plan review failed");
                  }
                }}
              >
                需要修改并重新规划
              </Button>
              <div className="text-xs text-muted-foreground">
                {submitPlanReview.isPending ? "Submitting…" : ""}
              </div>
            </div>
          </div>
        ) : null}

        {reviewTodos.length > 0 ? (
          <div className="mt-4 rounded-2xl border border-amber-300 bg-amber-50 p-4">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="text-sm font-semibold">Reviewer TODO</div>
              <div className="flex flex-wrap items-center gap-2">
                <button
                  type="button"
                  className={
                    todoFilter === "all"
                      ? "rounded-full bg-foreground px-2 py-1 text-[11px] font-medium text-background"
                      : "rounded-full border bg-background px-2 py-1 text-[11px] font-medium"
                  }
                  onClick={() => setTodoFilter("all")}
                >
                  All
                </button>
                <button
                  type="button"
                  className={
                    todoFilter === "blocker_major"
                      ? "rounded-full bg-foreground px-2 py-1 text-[11px] font-medium text-background"
                      : "rounded-full border bg-background px-2 py-1 text-[11px] font-medium"
                  }
                  onClick={() => setTodoFilter("blocker_major")}
                >
                  Blocker/Major
                </button>
                <button
                  type="button"
                  className={
                    todoFilter === "plan"
                      ? "rounded-full bg-foreground px-2 py-1 text-[11px] font-medium text-background"
                      : "rounded-full border bg-background px-2 py-1 text-[11px] font-medium"
                  }
                  onClick={() => setTodoFilter("plan")}
                >
                  Plan
                </button>
                <button
                  type="button"
                  className={
                    todoFilter === "minor"
                      ? "rounded-full bg-foreground px-2 py-1 text-[11px] font-medium text-background"
                      : "rounded-full border bg-background px-2 py-1 text-[11px] font-medium"
                  }
                  onClick={() => setTodoFilter("minor")}
                >
                  Minor
                </button>
                <Button
                  variant="secondary"
                  className="h-7 px-2 text-[11px]"
                  disabled={filteredReviewTodos.length === 0}
                  onClick={async () => {
                    try {
                      await navigator.clipboard.writeText(todoFixPrompt);
                      setTodoCopied(true);
                      window.setTimeout(() => setTodoCopied(false), 1000);
                    } catch {
                      // ignore
                    }
                  }}
                >
                  {todoCopied ? "Copied" : "Copy Fix Prompt"}
                </Button>
              </div>
            </div>
            <div className="mt-2 space-y-2">
              {filteredReviewTodos.slice(0, 12).map((it, idx) => (
                <div key={`todo-${idx}`} className="rounded-lg border bg-background p-2 text-xs">
                  <div className="text-muted-foreground">
                    [{it.priority || "minor"}] {it.type === "plan" ? "plan" : "issue"}
                    {it.type === "issue" && it.file ? ` · ${it.file}` : ""}
                    {it.line_hint ? ` (${it.line_hint})` : ""}
                    {it.type === "plan" && it.requirement ? ` · ${it.requirement}` : ""}
                  </div>
                  <div className="mt-1 whitespace-pre-wrap break-words text-sm">{it.task || "Pending action"}</div>
                </div>
              ))}
              {filteredReviewTodos.length === 0 ? (
                <div className="rounded-lg border bg-background p-2 text-xs text-muted-foreground">
                  No TODO items for current filter.
                </div>
              ) : null}
            </div>
          </div>
        ) : null}

        <div className="mt-6 grid grid-cols-1 gap-4 lg:grid-cols-[440px_1fr] lg:items-stretch">
          <section className="flex min-h-[640px] flex-col overflow-hidden rounded-2xl border bg-card">
            <div className="border-b bg-muted/10 p-4">
              <div className="flex items-center justify-between gap-3">
                <div className="flex items-center gap-2">
                  <span className="inline-flex h-2 w-2 rounded-full bg-emerald-500" />
                  <div className="text-sm font-semibold">跟随智能体的屏幕</div>
                  <div className="rounded-full border bg-background px-2 py-0.5 text-[10px] text-muted-foreground">
                    {streamEvents.length > 0 ? "SSE" : "Polling"}
                  </div>
                </div>
                <div className="flex items-center gap-2 text-xs text-muted-foreground">
                  <button
                    type="button"
                    onClick={() => setAutoFollow((v) => !v)}
                    className={
                      autoFollow
                        ? "rounded-full bg-foreground px-2 py-1 text-[10px] font-medium text-background"
                        : "rounded-full border bg-background px-2 py-1 text-[10px] font-medium"
                    }
                  >
                    {autoFollow ? "Auto-follow: ON" : "Auto-follow: OFF"}
                  </button>
                </div>
              </div>

              <div className="mt-3 rounded-xl border bg-background p-3">
                <div className="flex items-center justify-between gap-3">
                  <div className="text-xs text-muted-foreground">已处理 {completedNodes.size} 步</div>
                  <div className="text-xs text-muted-foreground">
                    当前节点：{currentNode ? titleForNode(currentNode) : "—"}
                  </div>
                </div>
                <div className="mt-2 h-1.5 w-full overflow-hidden rounded-full bg-muted">
                  <div
                    className="h-full rounded-full bg-foreground transition-all"
                    style={{
                      width:
                        nodes.length > 0
                          ? `${Math.min(100, Math.round((completedNodes.size / nodes.length) * 100))}%`
                          : "0%",
                    }}
                  />
                </div>
              </div>
            </div>

            <div ref={nodeListRef} className="flex-1 overflow-auto bg-muted/5 p-4">
              <div className="mb-4 rounded-2xl border bg-background p-4">
                <div className="text-xs font-semibold text-muted-foreground">用户提问</div>
                <div className="mt-2 whitespace-pre-wrap break-words text-sm">{run.data?.input || "—"}</div>
              </div>

              {polledEvents.isLoading && streamEvents.length === 0 ? (
                <div className="space-y-3">
                  <Skeleton className="h-24 w-full" />
                  <Skeleton className="h-24 w-full" />
                </div>
              ) : null}

              <div className="rounded-2xl border bg-background p-4">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="text-xs font-semibold text-muted-foreground">助手会话（聚合视图）</div>
                  <div className="text-[10px] text-muted-foreground">
                    session {runId.slice(0, 8)} · {sessionTimeline.length} 节点
                  </div>
                </div>

                {sessionTimeline.length > 0 ? (
                  <>
                    <div className="mt-3 rounded-2xl border bg-muted/10 p-3">
                      <div className="text-[11px] font-semibold text-muted-foreground">会话角色分组</div>
                      <div className="mt-2 flex flex-wrap gap-2">
                        {sessionRoleGroups.map((group) => {
                          const active = activeSessionRoleGroup?.key === group.key;
                          return (
                            <button
                              key={group.key}
                              type="button"
                              onClick={() => setOpenRoleGroup(group.key)}
                              className={
                                active
                                  ? "flex items-center gap-2 rounded-full border bg-foreground px-3 py-1.5 text-xs text-background"
                                  : "flex items-center gap-2 rounded-full border bg-background px-3 py-1.5 text-xs hover:bg-muted/30"
                              }
                            >
                              <span>{group.label}</span>
                              <span
                                className={
                                  active
                                    ? "rounded-full border border-background/40 bg-background/20 px-1.5 py-0.5 text-[10px]"
                                    : "rounded-full border bg-muted/10 px-1.5 py-0.5 text-[10px] text-muted-foreground"
                                }
                              >
                                {group.done}/{group.total}
                              </span>
                              {group.running > 0 ? (
                                <span
                                  className={
                                    active
                                      ? "rounded-full border border-background/40 bg-background/20 px-1.5 py-0.5 text-[10px]"
                                      : "rounded-full border bg-muted/10 px-1.5 py-0.5 text-[10px] text-muted-foreground"
                                  }
                                >
                                  running:{group.running}
                                </span>
                              ) : null}
                            </button>
                          );
                        })}
                      </div>

                      <div className="mt-3 flex flex-wrap gap-2">
                        {(activeSessionRoleGroup?.items ?? []).map((item) => {
                          const active = focusedSessionNode?.node === item.node;
                          return (
                            <button
                              key={item.node}
                              type="button"
                              onClick={() => setOpenNode(item.node)}
                              className={
                                active
                                  ? "flex items-center gap-2 rounded-full border bg-foreground px-3 py-1.5 text-xs text-background"
                                  : "flex items-center gap-2 rounded-full border bg-background px-3 py-1.5 text-xs hover:bg-muted/30"
                              }
                              title={item.previewLine}
                            >
                              <span className={active ? "inline-flex h-2 w-2 rounded-full bg-background/90" : nodeStatusDotClass(item.status)} />
                              <span className="max-w-[180px] truncate">#{item.index + 1} {titleForNode(item.node)}</span>
                              <span
                                className={
                                  active
                                    ? "rounded-full border border-background/40 bg-background/20 px-1.5 py-0.5 text-[10px] uppercase"
                                    : "rounded-full border bg-muted/10 px-1.5 py-0.5 text-[10px] uppercase text-muted-foreground"
                                }
                              >
                                {nodeStatusText(item.status)}
                              </span>
                            </button>
                          );
                        })}
                      </div>
                    </div>

                    <div className="mt-4 rounded-2xl border bg-muted/10 p-4">
                      <div className="flex items-start justify-between gap-3">
                        <div className="min-w-0">
                          <div className="flex flex-wrap items-center gap-2">
                            <span className="rounded-full border bg-muted/10 px-2 py-0.5 text-[10px] font-medium text-muted-foreground">
                              聚焦节点
                            </span>
                            <span className="truncate text-sm font-semibold">
                              {focusedSessionNode ? titleForNode(focusedSessionNode.node) : "—"}
                            </span>
                            {focusedSessionNode ? (
                              <span className={nodeStatusBadgeClass(focusedSessionNode.status)}>
                                {nodeStatusText(focusedSessionNode.status)}
                              </span>
                            ) : null}
                          </div>
                          <div className="mt-1 whitespace-normal break-words text-xs text-muted-foreground">
                            {focusedSessionNode?.previewLine || "waiting…"}
                          </div>
                        </div>
                        <div className="shrink-0 text-xs text-muted-foreground">
                          {focusedSessionNode?.checkpoint ? fmtTime(focusedSessionNode.checkpoint.created_at) : ""}
                        </div>
                      </div>
                      <div className="mt-3 whitespace-pre-wrap break-words text-sm leading-6">
                        {focusedSessionNode?.latestOutput || "暂无输出。"}
                      </div>
                      <div className="mt-3 flex items-center justify-end gap-2">
                        <Button
                          variant="secondary"
                          className="h-8 px-3 text-xs"
                          disabled={ctlPending || !focusedSessionNode}
                          onClick={() => {
                            if (!focusedSessionNode) return;
                            rerunFromNode(focusedSessionNode.node);
                          }}
                        >
                          Re-run from focused node
                        </Button>
                      </div>
                    </div>

                    {focusedSessionNode && focusedSessionNode.outputs.length > 1 ? (
                      <details className="mt-3 rounded-2xl border bg-background p-4">
                        <summary className="cursor-pointer text-xs font-semibold text-muted-foreground">
                          查看聚焦节点历史输出（{focusedSessionNode.outputs.length - 1} 条）
                        </summary>
                        <div className="mt-3 space-y-3">
                          {focusedSessionNode.outputs.slice(0, -1).map((text, outIdx) => (
                            <div key={`${focusedSessionNode.node}-out-${outIdx}`} className="rounded-2xl border bg-muted/10 p-4">
                              <div className="text-[10px] text-muted-foreground">output {outIdx + 1}</div>
                              <div className="mt-2 whitespace-pre-wrap break-words text-sm leading-6">{text}</div>
                            </div>
                          ))}
                        </div>
                      </details>
                    ) : null}

                    {focusedSessionNode?.checkpoint ? (
                      <details className="mt-3 rounded-2xl border bg-background p-4">
                        <summary className="cursor-pointer text-xs font-semibold text-muted-foreground">
                          查看聚焦节点详情（state JSON）
                        </summary>
                        <div className="mt-3 h-56">
                          <LineNumberedCode value={JSON.stringify(focusedSessionNode.checkpoint.state, null, 2)} />
                        </div>
                      </details>
                    ) : null}

                    {assistantSessionDigest ? (
                      <details className="mt-3 rounded-2xl border bg-background p-4">
                        <summary className="cursor-pointer text-xs font-semibold text-muted-foreground">
                          查看助手会话聚合输出
                        </summary>
                        <div className="mt-3 max-h-72 overflow-auto whitespace-pre-wrap break-words text-sm leading-6">
                          {assistantSessionDigest}
                        </div>
                      </details>
                    ) : null}
                  </>
                ) : (
                  <div className="mt-3 rounded-2xl border bg-background p-4 text-sm text-muted-foreground">
                    等待节点开始…
                  </div>
                )}
              </div>
            </div>

            <div className="border-t bg-background p-4">
              <div className="text-xs font-semibold text-muted-foreground">最终输出</div>
              <div className="mt-2 whitespace-pre-wrap break-words text-sm text-muted-foreground">
                {run.data?.output_text || "No output yet."}
              </div>
              {run.data?.error ? <div className="mt-3 text-sm text-destructive">{run.data.error}</div> : null}
            </div>
          </section>

          <section className="flex min-h-[640px] flex-col overflow-hidden rounded-2xl border border-sky-200 bg-card shadow-[0_0_0_3px_rgba(56,189,248,0.15)]">
            <div className="border-b bg-muted/10 p-4">
              <div className="flex items-center justify-between gap-3">
                <div className="min-w-0">
                  <div className="text-sm font-semibold">代码工作区</div>
                  <div className="mt-1 truncate text-xs text-muted-foreground">
                    {selected
                      ? selected.name
                      : selectedLivePath
                        ? selectedLivePath
                        : liveFiles.length > 0
                          ? "Live files…"
                          : "Waiting for artifacts…"}
                  </div>
                </div>
                <div className="flex items-center gap-2">
                  <Button
                    variant="secondary"
                    className="h-8 px-3 text-xs"
                    disabled={!artifactDetail.data && !selectedLivePath}
                    onClick={async () => {
                      try {
                        await navigator.clipboard.writeText(selectedText);
                        setCopied(true);
                        window.setTimeout(() => setCopied(false), 900);
                      } catch {
                        // ignore
                      }
                    }}
                  >
                    {copied ? "Copied" : "Copy"}
                  </Button>
                  <Button
                    variant="secondary"
                    className="h-8 px-3 text-xs"
                    disabled={!selectedArtifactId}
                    onClick={async () => {
                      if (!selectedArtifactId) return;
                      const res = await fetch(`/api/runs/${runId}/artifacts/${selectedArtifactId}/download`, {
                        credentials: "include",
                      });
                      if (!res.ok) return;
                      const blob = await res.blob();
                      const a = allArtifacts.find((x) => x.id === selectedArtifactId);
                      const name = a?.name || `artifact.${extFromMime(a?.mime_type || "text/plain")}`;
                      const url = URL.createObjectURL(blob);
                      const link = document.createElement("a");
                      link.href = url;
                      link.download = name;
                      document.body.appendChild(link);
                      link.click();
                      link.remove();
                      URL.revokeObjectURL(url);
                    }}
                  >
                    Download
                  </Button>
                  <Button
                    variant="secondary"
                    className="h-8 px-3 text-xs"
                    disabled={sandboxExec.isPending || (!interpCode.trim() && !selectedArtifactId)}
                    onClick={async () => {
                      setInterpError("");
                      setInterpResult(null);
                      try {
                        const data = await sandboxExec.mutateAsync({
                          artifact_id: selectedArtifactId || null,
                          code: interpCode || null,
                          language: interpLang,
                          entry_filename: selected?.name || null,
                          stdin: interpStdin || null,
                          timeout_sec: interpTimeout,
                        });
                        setInterpResult(data);
                      } catch (err) {
                        const e = err as { body?: { detail?: string } };
                        setInterpError(e?.body?.detail || "Sandbox execution failed");
                      }
                    }}
                  >
                    {sandboxExec.isPending ? "Running…" : "Run in Sandbox"}
                  </Button>
                  <Button
                    variant="secondary"
                    className="h-8 px-3 text-xs"
                    onClick={() => {
                      window.location.href = `/api/runs/${runId}/workspace.zip`;
                    }}
                  >
                    Export ZIP
                  </Button>
                </div>
              </div>

              <div className="mt-3 flex items-center justify-between gap-3">
                <div className="flex min-w-0 items-center gap-2">
                  <input
                    value={fileQuery}
                    onChange={(e) => setFileQuery(e.target.value)}
                    placeholder="搜索文件…"
                    className="h-9 w-64 rounded-xl border bg-background px-3 text-sm outline-none focus:ring-2 focus:ring-foreground/20"
                  />
                  <button
                    type="button"
                    onClick={() => setShowMeta((v) => !v)}
                    className={
                      showMeta
                        ? "rounded-full bg-foreground px-3 py-1 text-xs font-medium text-background"
                        : "rounded-full border bg-background px-3 py-1 text-xs font-medium"
                    }
                  >
                    {showMeta ? "隐藏元文件" : "显示元文件"}
                  </button>
                </div>
                <div className="text-xs text-muted-foreground">{arts.isLoading ? "Loading…" : ""}</div>
              </div>
            </div>

              <div className="grid flex-1 grid-cols-1 overflow-hidden md:grid-cols-[280px_1fr]">
              <aside className="overflow-auto border-r bg-background p-3">
                {arts.isLoading ? <Skeleton className="h-6 w-full" /> : null}

                <div className="rounded-xl border bg-muted/10 p-2 text-xs text-muted-foreground">文件</div>
                <div className="mt-2 space-y-1">
                  {codeArtifacts.length > 0 ? (
                    tree.children.map((n) => renderTreeNode(n, 0))
                  ) : liveFiles.length > 0 ? (
                    liveFiles
                      .filter((f) => (fileQuery.trim() ? f.path.toLowerCase().includes(fileQuery.trim().toLowerCase()) : true))
                      .map((f) => {
                        const active = f.path === selectedLivePath;
                        return (
                          <button
                            key={f.path}
                            type="button"
                            onClick={() => setSelectedLivePath(f.path)}
                            className={
                              active
                                ? "flex w-full items-center justify-between rounded-lg bg-foreground px-2 py-1.5 text-left text-xs text-background"
                                : "flex w-full items-center justify-between rounded-lg px-2 py-1.5 text-left text-xs hover:bg-muted/40"
                            }
                            title={f.path}
                          >
                            <span className="truncate">{f.path}</span>
                            <span className="ml-2 text-[10px] opacity-70">{mimeFromPath(f.path).split("/").pop()}</span>
                          </button>
                        );
                      })
                  ) : null}

                  {arts.data && codeArtifacts.length === 0 ? (
                    <div className="px-2 py-2 text-xs text-muted-foreground">Waiting for artifacts…</div>
                  ) : null}
                </div>

                {showMeta && metaArtifacts.length > 0 ? (
                  <div className="mt-4">
                    <div className="rounded-xl border bg-muted/10 p-2 text-xs text-muted-foreground">元文件</div>
                    <div className="mt-2 space-y-1">
                      {metaArtifacts.map((a) => (
                        <button
                          key={a.id}
                          type="button"
                          onClick={() => setSelectedArtifactId(a.id)}
                          className={
                            a.id === selectedArtifactId
                              ? "flex w-full items-center justify-between rounded-lg bg-foreground px-2 py-1.5 text-left text-xs text-background"
                              : "flex w-full items-center justify-between rounded-lg px-2 py-1.5 text-left text-xs hover:bg-muted/40"
                          }
                          title={a.name}
                        >
                          <span className="truncate">{a.name}</span>
                          <span className="ml-2 text-[10px] opacity-70">{a.mime_type.split("/").pop()}</span>
                        </button>
                      ))}
                    </div>
                  </div>
                ) : null}
              </aside>

              <div className="flex min-w-0 flex-col overflow-hidden bg-background p-3">
                {codeArtifacts.length > 0 || metaArtifacts.length > 0 ? (
                  <Tabs value={selectedArtifactId} onValueChange={setSelectedArtifactId}>
                    <div className="flex items-center justify-between gap-3">
                      <TabsList variant="line" className="max-w-full overflow-auto">
                        {openArtifacts.map((a) => (
                          <TabsTrigger key={a.id} value={a.id} className="text-xs">
                            {a.name}
                          </TabsTrigger>
                        ))}
                      </TabsList>
                    </div>

                    {openTabs.map((id) => (
                      <TabsContent key={id} value={id} className="mt-3 h-full">
                        {id === selectedArtifactId && artifactDetail.isLoading ? (
                          <Skeleton className="h-20 w-full" />
                        ) : null}
                        {id === selectedArtifactId && artifactDetail.data ? (
                          <CodeEditor
                            path={selected?.name || ""}
                            value={
                              artifactDetail.data.content_text
                                ? artifactDetail.data.content_text
                                : artifactDetail.data.content_json
                                  ? JSON.stringify(artifactDetail.data.content_json, null, 2)
                                  : ""
                            }
                            readOnly
                            height={560}
                          />
                        ) : null}
                      </TabsContent>
                    ))}
                  </Tabs>
                ) : liveFiles.length > 0 ? (
                  <div className="h-full">
                    <div className="rounded-xl border bg-muted/10 px-3 py-2 text-xs text-muted-foreground">
                      Live rendering from checkpoints (artifacts will appear when run finishes).
                    </div>
                    <div className="mt-3">
                      <CodeEditor
                        path={selectedLivePath || "live.txt"}
                        value={liveFiles.find((f) => f.path === selectedLivePath)?.content ?? ""}
                        readOnly
                        height={560}
                      />
                    </div>
                  </div>
                ) : (
                  <div className="rounded-xl border bg-muted/10 p-4 text-sm text-muted-foreground">
                    Waiting for artifacts…
                  </div>
                )}

                <div className="mt-3 rounded-xl border bg-muted/10 p-3">
                  <div className="flex flex-wrap items-center gap-2">
                    <div className="text-xs font-semibold text-muted-foreground">代码解释器</div>
                    <select
                      value={interpLang}
                      onChange={(e) => setInterpLang(e.target.value)}
                      className="h-8 rounded-lg border bg-background px-2 text-xs"
                    >
                      <option value="python">python</option>
                      <option value="javascript">javascript</option>
                      <option value="bash">bash</option>
                    </select>
                    <input
                      type="number"
                      min={1}
                      max={20}
                      value={interpTimeout}
                      onChange={(e) => setInterpTimeout(Number(e.target.value || "8"))}
                      className="h-8 w-24 rounded-lg border bg-background px-2 text-xs"
                    />
                    <span className="text-xs text-muted-foreground">timeout(s)</span>
                  </div>

                  <div className="mt-2">
                    <CodeEditor
                      path={selected?.name || "sandbox.py"}
                      value={interpCode}
                      onChange={setInterpCode}
                      height={220}
                    />
                  </div>

                  <div className="mt-2">
                    <div className="text-xs text-muted-foreground">stdin</div>
                    <CodeEditor path="stdin.txt" value={interpStdin} onChange={setInterpStdin} height={100} />
                  </div>

                  <div className="mt-2 rounded-lg border bg-background p-2 text-xs">
                    {interpError ? <div className="whitespace-pre-wrap text-destructive">{interpError}</div> : null}
                    {interpResult ? (
                      <div className="space-y-2">
                        <div className="text-muted-foreground">
                          status: {interpResult.ok ? "ok" : "failed"} | code: {interpResult.exit_code} | time:{" "}
                          {interpResult.duration_ms}ms
                        </div>
                        <div>
                          <div className="text-muted-foreground">stdout</div>
                          <pre className="max-h-40 overflow-auto whitespace-pre-wrap rounded bg-muted/20 p-2">
                            {interpResult.stdout || "(empty)"}
                          </pre>
                        </div>
                        <div>
                          <div className="text-muted-foreground">stderr</div>
                          <pre className="max-h-40 overflow-auto whitespace-pre-wrap rounded bg-muted/20 p-2">
                            {interpResult.stderr || "(empty)"}
                          </pre>
                        </div>
                      </div>
                    ) : !interpError ? (
                      <div className="text-muted-foreground">Run selected code in isolated sandbox.</div>
                    ) : null}
                  </div>
                </div>
              </div>
            </div>
          </section>
        </div>
      </main>
    </div>
  );
}
