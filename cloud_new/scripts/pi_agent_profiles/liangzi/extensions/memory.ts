import { DatabaseSync } from "node:sqlite";
import { defineTool, type ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { Type } from "typebox";

const CATEGORIES = new Set(["preference", "fact", "habit", "relationship", "device", "other"]);
const SENSITIVITIES = new Set(["normal", "sensitive", "secret"]);

const findTool = defineTool({
	name: "memory_find",
	label: "Find Memory",
	description: "Search durable user profile memory.",
	promptSnippet: "Search durable user memory by query, category, or key",
	promptGuidelines: ["Use memory_find before answering questions that depend on stable user preferences or facts."],
	parameters: Type.Object({
		query: Type.Optional(Type.String({ description: "Text to search in key or value" })),
		category: Type.Optional(Type.String({ description: "preference, fact, habit, relationship, device, or other" })),
		limit: Type.Optional(Type.Number({ description: "Maximum result count" })),
	}),
	async execute(_toolCallId, params) {
		const rows = findMemory(params.query ?? "", params.category ?? "", params.limit ?? 8);
		return {
			content: [{ type: "text", text: JSON.stringify(rows) }],
			details: { memories: rows, memory_ids: rows.map((row) => row.id) },
		};
	},
});

const upsertTool = defineTool({
	name: "memory_upsert",
	label: "Save Memory",
	description: "Create or update one durable user profile memory.",
	promptSnippet: "Save or update durable user memory",
	promptGuidelines: [
		"Use memory_upsert only for durable user preferences, habits, facts, relationships, or device settings.",
		"Prefer updating an existing memory key instead of creating duplicates.",
	],
	parameters: Type.Object({
		category: Type.String({ description: "preference, fact, habit, relationship, device, or other" }),
		key: Type.String({ description: "Stable memory key" }),
		value: Type.String({ description: "Memory value" }),
		sensitivity: Type.Optional(Type.String({ description: "normal, sensitive, or secret" })),
		confidence: Type.Optional(Type.Number({ description: "0 to 1 confidence score" })),
	}),
	async execute(_toolCallId, params) {
		const memory = upsertMemory({
			category: requireAllowed(params.category, CATEGORIES, "category"),
			key: requireText(params.key, "key"),
			value: requireText(params.value, "value"),
			sensitivity: requireAllowed(params.sensitivity ?? "normal", SENSITIVITIES, "sensitivity"),
			confidence: clampConfidence(params.confidence),
		});
		return {
			content: [{ type: "text", text: `saved memory ${memory.id}` }],
			details: { memory_ids: [memory.id], memory },
		};
	},
});

const deleteTool = defineTool({
	name: "memory_delete",
	label: "Delete Memory",
	description: "Delete one durable user profile memory by category and key.",
	promptSnippet: "Delete durable user memory by category and key",
	promptGuidelines: ["Use memory_delete when the user asks you to forget or correct a stored memory."],
	parameters: Type.Object({
		category: Type.String({ description: "Memory category" }),
		key: Type.String({ description: "Memory key" }),
	}),
	async execute(_toolCallId, params) {
		const deleted = deleteMemory(
			requireAllowed(params.category, CATEGORIES, "category"),
			requireText(params.key, "key"),
		);
		return {
			content: [{ type: "text", text: deleted ? "deleted memory" : "memory not found" }],
			details: { deleted },
		};
	},
});

export default function (pi: ExtensionAPI) {
	initDb();
	pi.registerTool(findTool);
	pi.registerTool(upsertTool);
	pi.registerTool(deleteTool);

	pi.on("before_agent_start", async (event) => {
		const snapshot = profileSnapshot();
		if (!snapshot) return undefined;
		return {
			systemPrompt: `${event.systemPrompt}\n\n用户长期画像快照：\n${snapshot}`,
		};
	});
}

interface MemoryRow {
	id: string;
	category: string;
	key: string;
	value: string;
	sensitivity: string;
	confidence: number;
	updated_at: string;
}

function db(): DatabaseSync {
	const dbPath = process.env.PIXEL_SOUL_MEMORY_DB;
	if (!dbPath) throw new Error("PIXEL_SOUL_MEMORY_DB is required");
	return new DatabaseSync(dbPath);
}

function initDb(): void {
	const database = db();
	database.exec(`
		CREATE TABLE IF NOT EXISTS user_profile_memory (
			id TEXT PRIMARY KEY,
			user_id TEXT NOT NULL,
			category TEXT NOT NULL,
			key TEXT NOT NULL,
			value TEXT NOT NULL,
			sensitivity TEXT NOT NULL DEFAULT 'normal',
			confidence REAL NOT NULL DEFAULT 1.0,
			created_at TEXT NOT NULL,
			updated_at TEXT NOT NULL,
			UNIQUE(user_id, category, key)
		);
		CREATE TABLE IF NOT EXISTS memory_events (
			id INTEGER PRIMARY KEY AUTOINCREMENT,
			user_id TEXT NOT NULL,
			event_type TEXT NOT NULL,
			memory_id TEXT,
			created_at TEXT NOT NULL
		);
	`);
	database.close();
}

function findMemory(query: string, category: string, limit: number): MemoryRow[] {
	const database = db();
	const scopedCategory = category && CATEGORIES.has(category) ? category : "";
	const like = `%${query.trim()}%`;
	const rows = database
		.prepare(`
			SELECT id, category, key, value, sensitivity, confidence, updated_at
			FROM user_profile_memory
			WHERE user_id = ?
			  AND (? = '' OR category = ?)
			  AND (? = '' OR key LIKE ? OR value LIKE ?)
			ORDER BY updated_at DESC
			LIMIT ?
		`)
		.all(userId(), scopedCategory, scopedCategory, query.trim(), like, like, safeLimit(limit));
	database.close();
	return rows.map(toMemoryRow);
}

function upsertMemory(input: {
	category: string;
	key: string;
	value: string;
	sensitivity: string;
	confidence: number;
}): MemoryRow {
	const database = db();
	const now = new Date().toISOString();
	const id = `${userId()}:${input.category}:${input.key}`;
	database
		.prepare(`
			INSERT INTO user_profile_memory
				(id, user_id, category, key, value, sensitivity, confidence, created_at, updated_at)
			VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
			ON CONFLICT(user_id, category, key) DO UPDATE SET
				value = excluded.value,
				sensitivity = excluded.sensitivity,
				confidence = excluded.confidence,
				updated_at = excluded.updated_at
		`)
		.run(id, userId(), input.category, input.key, input.value, input.sensitivity, input.confidence, now, now);
	recordEvent(database, "upsert", id, now);
	const row = database
		.prepare("SELECT id, category, key, value, sensitivity, confidence, updated_at FROM user_profile_memory WHERE id = ?")
		.get(id);
	database.close();
	return toMemoryRow(row);
}

function deleteMemory(category: string, key: string): boolean {
	const database = db();
	const id = `${userId()}:${category}:${key}`;
	const result = database.prepare("DELETE FROM user_profile_memory WHERE user_id = ? AND category = ? AND key = ?").run(userId(), category, key);
	recordEvent(database, "delete", id, new Date().toISOString());
	database.close();
	return result.changes > 0;
}

function profileSnapshot(): string {
	const memories = findMemory("", "", 12).filter((memory) => memory.sensitivity === "normal");
	return memories.map((memory) => `- ${memory.category}.${memory.key}: ${memory.value}`).join("\n");
}

function recordEvent(database: DatabaseSync, eventType: string, memoryId: string, now: string): void {
	database.prepare("INSERT INTO memory_events (user_id, event_type, memory_id, created_at) VALUES (?, ?, ?, ?)").run(
		userId(),
		eventType,
		memoryId,
		now,
	);
}

function userId(): string {
	const value = process.env.PIXEL_SOUL_USER_ID;
	if (!value) throw new Error("PIXEL_SOUL_USER_ID is required");
	return value;
}

function requireText(value: string, name: string): string {
	const text = String(value ?? "").trim();
	if (!text) throw new Error(`${name} is required`);
	return text;
}

function requireAllowed(value: string, allowed: Set<string>, name: string): string {
	const text = requireText(value, name);
	if (!allowed.has(text)) throw new Error(`invalid ${name}: ${text}`);
	return text;
}

function clampConfidence(value: number | undefined): number {
	if (typeof value !== "number" || Number.isNaN(value)) return 1;
	return Math.max(0, Math.min(1, value));
}

function safeLimit(value: number): number {
	if (typeof value !== "number" || Number.isNaN(value)) return 8;
	return Math.max(1, Math.min(20, Math.floor(value)));
}

function toMemoryRow(row: unknown): MemoryRow {
	const payload = row as Record<string, unknown>;
	return {
		id: String(payload.id ?? ""),
		category: String(payload.category ?? ""),
		key: String(payload.key ?? ""),
		value: String(payload.value ?? ""),
		sensitivity: String(payload.sensitivity ?? "normal"),
		confidence: Number(payload.confidence ?? 1),
		updated_at: String(payload.updated_at ?? ""),
	};
}
