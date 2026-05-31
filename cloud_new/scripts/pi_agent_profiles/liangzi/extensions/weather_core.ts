import { existsSync, mkdirSync, readFileSync, renameSync, writeFileSync } from "node:fs";
import { join } from "node:path";

const GEOCODE_TTL_MS = 30 * 24 * 60 * 60 * 1000;
const FORECAST_TTL_MS = 15 * 60 * 1000;
const REQUEST_TIMEOUT_MS = 10_000;

const GEOCODE_CACHE_FILE = "geocode_cache.json";
const FORECAST_CACHE_FILE = "forecast_cache.json";

const LOCATION_ALIASES: Record<string, { name: string; countryCode: string }> = {
	// Taiwan
	台北: { name: "Taipei", countryCode: "TW" },
	臺北: { name: "Taipei", countryCode: "TW" },
	台北市: { name: "Taipei", countryCode: "TW" },
	臺北市: { name: "Taipei", countryCode: "TW" },
	新北: { name: "New Taipei", countryCode: "TW" },
	新北市: { name: "New Taipei", countryCode: "TW" },
	桃園: { name: "Taoyuan", countryCode: "TW" },
	桃园: { name: "Taoyuan", countryCode: "TW" },
	台中: { name: "Taichung", countryCode: "TW" },
	臺中: { name: "Taichung", countryCode: "TW" },
	台南: { name: "Tainan", countryCode: "TW" },
	臺南: { name: "Tainan", countryCode: "TW" },
	高雄: { name: "Kaohsiung", countryCode: "TW" },
	基隆: { name: "Keelung", countryCode: "TW" },
	新竹: { name: "Hsinchu", countryCode: "TW" },
	嘉義: { name: "Chiayi", countryCode: "TW" },
	嘉义: { name: "Chiayi", countryCode: "TW" },
	屏東: { name: "Pingtung", countryCode: "TW" },
	屏东: { name: "Pingtung", countryCode: "TW" },
	宜蘭: { name: "Yilan", countryCode: "TW" },
	宜兰: { name: "Yilan", countryCode: "TW" },
	花蓮: { name: "Hualien", countryCode: "TW" },
	花莲: { name: "Hualien", countryCode: "TW" },
	台東: { name: "Taitung", countryCode: "TW" },
	臺東: { name: "Taitung", countryCode: "TW" },
	台东: { name: "Taitung", countryCode: "TW" },

	// Mainland China common cities
	北京: { name: "Beijing", countryCode: "CN" },
	上海: { name: "Shanghai", countryCode: "CN" },
	广州: { name: "Guangzhou", countryCode: "CN" },
	廣州: { name: "Guangzhou", countryCode: "CN" },
	深圳: { name: "Shenzhen", countryCode: "CN" },
	杭州: { name: "Hangzhou", countryCode: "CN" },
	南京: { name: "Nanjing", countryCode: "CN" },
	成都: { name: "Chengdu", countryCode: "CN" },
	重庆: { name: "Chongqing", countryCode: "CN" },
	重慶: { name: "Chongqing", countryCode: "CN" },
	武汉: { name: "Wuhan", countryCode: "CN" },
	武漢: { name: "Wuhan", countryCode: "CN" },
	西安: { name: "Xi'an", countryCode: "CN" },
	苏州: { name: "Suzhou", countryCode: "CN" },
	蘇州: { name: "Suzhou", countryCode: "CN" },
	天津: { name: "Tianjin", countryCode: "CN" },
	青岛: { name: "Qingdao", countryCode: "CN" },
	青島: { name: "Qingdao", countryCode: "CN" },
	厦门: { name: "Xiamen", countryCode: "CN" },
	廈門: { name: "Xiamen", countryCode: "CN" },

	// Other common places
	东京: { name: "Tokyo", countryCode: "JP" },
	東京: { name: "Tokyo", countryCode: "JP" },
	大阪: { name: "Osaka", countryCode: "JP" },
	京都: { name: "Kyoto", countryCode: "JP" },
	首尔: { name: "Seoul", countryCode: "KR" },
	首爾: { name: "Seoul", countryCode: "KR" },
	新加坡: { name: "Singapore", countryCode: "SG" },
	香港: { name: "Hong Kong", countryCode: "HK" },
	澳门: { name: "Macao", countryCode: "MO" },
	澳門: { name: "Macao", countryCode: "MO" },
};

const WEATHER_EN: Record<number, string> = {
	0: "clear sky",
	1: "mainly clear",
	2: "partly cloudy",
	3: "overcast",
	45: "fog",
	48: "depositing rime fog",
	51: "light drizzle",
	53: "moderate drizzle",
	55: "dense drizzle",
	56: "light freezing drizzle",
	57: "dense freezing drizzle",
	61: "slight rain",
	63: "moderate rain",
	65: "heavy rain",
	66: "light freezing rain",
	67: "heavy freezing rain",
	71: "slight snow fall",
	73: "moderate snow fall",
	75: "heavy snow fall",
	77: "snow grains",
	80: "slight rain showers",
	81: "moderate rain showers",
	82: "violent rain showers",
	85: "slight snow showers",
	86: "heavy snow showers",
	95: "thunderstorm",
	96: "thunderstorm with slight hail",
	99: "thunderstorm with heavy hail",
};

const WEATHER_ZH: Record<number, string> = {
	0: "晴朗",
	1: "大致晴朗",
	2: "局部多云",
	3: "阴天",
	45: "有雾",
	48: "雾凇",
	51: "小毛毛雨",
	53: "中等毛毛雨",
	55: "强毛毛雨",
	56: "轻微冻毛毛雨",
	57: "强冻毛毛雨",
	61: "小雨",
	63: "中雨",
	65: "大雨",
	66: "轻微冻雨",
	67: "强冻雨",
	71: "小雪",
	73: "中雪",
	75: "大雪",
	77: "雪粒",
	80: "小阵雨",
	81: "中等阵雨",
	82: "强阵雨",
	85: "小阵雪",
	86: "大阵雪",
	95: "雷雨",
	96: "雷雨伴小冰雹",
	99: "雷雨伴大冰雹",
};

const memoryGeocodeCache = new Map<string, CacheEntry<ResolvedLocation>>();
const memoryForecastCache = new Map<string, CacheEntry<WeatherResult>>();

export interface WeatherQueryInput {
	location: string;
	days?: number;
	lang?: string;
	countryCode?: string;
	useCache?: boolean;
}

export interface WeatherCoreOptions {
	cacheDir?: string;
	fetchJson?: (url: URL) => Promise<Record<string, unknown>>;
	nowMs?: () => number;
	nowText?: () => string;
}

export interface NormalizedLocation {
	query: string;
	search_name: string;
	country_code: string;
	alias_hit: boolean;
}

interface CacheEntry<T> {
	savedAt: number;
	data: T;
}

interface CacheMeta {
	hit: boolean;
	type: "geocode" | "forecast";
	ttl_seconds: number;
}

interface ResolvedLocation {
	query: string;
	search_name: string;
	alias_hit: boolean;
	name: string;
	country: string;
	country_code: string;
	admin1: string;
	latitude: number;
	longitude: number;
	timezone: string;
	geocode_cache: CacheMeta;
}

interface WeatherResult {
	ok: boolean;
	source: "open-meteo";
	generated_at: string;
	location?: ResolvedLocation;
	current?: Record<string, unknown>;
	daily?: Record<string, unknown>[];
	forecast_cache?: CacheMeta;
	error?: { type: string; message: string };
}

export async function queryWeather(input: WeatherQueryInput, options: WeatherCoreOptions = {}): Promise<WeatherResult> {
	try {
		const location = await resolveLocation(requireText(input.location, "location"), input.countryCode, input.useCache !== false, options);
		return await fetchForecast(location, safeDays(input.days), normalizeLang(input.lang), input.useCache !== false, options);
	} catch (error) {
		return {
			ok: false,
			source: "open-meteo",
			generated_at: nowText(options),
			error: {
				type: error instanceof Error ? error.name : "Error",
				message: error instanceof Error ? error.message : String(error),
			},
		};
	}
}

export function normalizeLocation(location: string, countryCode?: string): NormalizedLocation {
	const raw = location.trim();
	const fallbackCountryCode = normalizeCountryCode(countryCode);
	const alias = LOCATION_ALIASES[raw];
	if (alias) {
		return {
			query: raw,
			search_name: alias.name,
			country_code: alias.countryCode || fallbackCountryCode,
			alias_hit: true,
		};
	}
	return {
		query: raw,
		search_name: raw,
		country_code: fallbackCountryCode,
		alias_hit: false,
	};
}

export function safeDays(value: unknown): number {
	if (typeof value !== "number" || Number.isNaN(value)) return 3;
	return Math.max(3, Math.min(7, Math.floor(value)));
}

export function weatherSummary(code: unknown, lang: string = "zh"): string {
	if (code === null || code === undefined) return lang.startsWith("zh") ? "未知" : "unknown";
	const codeInt = typeof code === "number" ? code : Number.parseInt(String(code), 10);
	if (Number.isNaN(codeInt)) return `weather code ${code}`;
	if (lang.startsWith("zh")) return WEATHER_ZH[codeInt] ?? `天气代码 ${codeInt}`;
	return WEATHER_EN[codeInt] ?? `weather code ${codeInt}`;
}

async function resolveLocation(
	location: string,
	countryCode: string | undefined,
	useCache: boolean,
	options: WeatherCoreOptions,
): Promise<ResolvedLocation> {
	const normalized = normalizeLocation(location, countryCode);
	const cacheKey = stableKey({ name: normalized.search_name.toLowerCase(), country_code: normalized.country_code });
	const cached = useCache ? getCached<ResolvedLocation>(GEOCODE_CACHE_FILE, memoryGeocodeCache, cacheKey, GEOCODE_TTL_MS, options) : null;
	if (cached) return { ...cached, geocode_cache: cacheMeta("geocode", true) };

	const url = new URL("https://geocoding-api.open-meteo.com/v1/search");
	url.searchParams.set("name", normalized.search_name);
	url.searchParams.set("count", "1");
	url.searchParams.set("language", "zh");
	url.searchParams.set("format", "json");
	if (normalized.country_code) url.searchParams.set("countryCode", normalized.country_code);

	const data = await fetchJson(url, options);
	const results = Array.isArray(data.results) ? data.results : [];
	if (results.length === 0) throw new Error(`找不到城市：${location}`);

	const first = objectValue(results[0]);
	const resolved: ResolvedLocation = {
		query: normalized.query,
		search_name: normalized.search_name,
		alias_hit: normalized.alias_hit,
		name: String(first.name ?? location),
		country: String(first.country ?? ""),
		country_code: String(first.country_code ?? normalized.country_code),
		admin1: String(first.admin1 ?? ""),
		latitude: numberValue(first.latitude, "latitude"),
		longitude: numberValue(first.longitude, "longitude"),
		timezone: String(first.timezone ?? "auto"),
		geocode_cache: cacheMeta("geocode", false),
	};
	setCached(GEOCODE_CACHE_FILE, memoryGeocodeCache, cacheKey, resolved, options);
	return resolved;
}

async function fetchForecast(
	location: ResolvedLocation,
	days: number,
	lang: string,
	useCache: boolean,
	options: WeatherCoreOptions,
): Promise<WeatherResult> {
	const cacheKey = stableKey({
		lat: roundForCache(location.latitude),
		lon: roundForCache(location.longitude),
		timezone: location.timezone,
		days,
		lang,
	});
	const cached = useCache ? getCached<WeatherResult>(FORECAST_CACHE_FILE, memoryForecastCache, cacheKey, FORECAST_TTL_MS, options) : null;
	if (cached) {
		return {
			...cached,
			generated_at: nowText(options),
			forecast_cache: cacheMeta("forecast", true),
			location: cached.location ? { ...cached.location, geocode_cache: location.geocode_cache } : location,
		};
	}

	const url = new URL("https://api.open-meteo.com/v1/forecast");
	url.searchParams.set("latitude", String(location.latitude));
	url.searchParams.set("longitude", String(location.longitude));
	url.searchParams.set("timezone", location.timezone || "auto");
	url.searchParams.set("forecast_days", String(days));
	url.searchParams.set("current", "temperature_2m,relative_humidity_2m,precipitation,rain,weather_code,wind_speed_10m");
	url.searchParams.set("daily", "weather_code,temperature_2m_max,temperature_2m_min,precipitation_sum,precipitation_probability_max");

	const data = await fetchJson(url, options);
	const result: WeatherResult = {
		ok: true,
		source: "open-meteo",
		generated_at: nowText(options),
		location,
		current: currentWeather(data.current, lang),
		daily: dailyWeather(data.daily, lang),
		forecast_cache: cacheMeta("forecast", false),
	};
	setCached(FORECAST_CACHE_FILE, memoryForecastCache, cacheKey, result, options);
	return result;
}

async function fetchJson(url: URL, options: WeatherCoreOptions): Promise<Record<string, unknown>> {
	if (options.fetchJson) return options.fetchJson(url);
	const controller = new AbortController();
	const timeout = setTimeout(() => controller.abort(), REQUEST_TIMEOUT_MS);
	try {
		const response = await fetch(url, {
			headers: { "User-Agent": "pixel-soul-weather/1.0" },
			signal: controller.signal,
		});
		if (!response.ok) throw new Error(`weather http ${response.status}`);
		const data = await response.json();
		if (!data || typeof data !== "object") throw new Error("weather response is not an object");
		return data as Record<string, unknown>;
	} finally {
		clearTimeout(timeout);
	}
}

function currentWeather(current: unknown, lang: string): Record<string, unknown> {
	const value = objectValue(current);
	const code = numberValue(value.weather_code, "weather_code");
	return {
		time: String(value.time ?? ""),
		temperature_c: numberValue(value.temperature_2m, "temperature_2m"),
		relative_humidity_percent: numberValue(value.relative_humidity_2m, "relative_humidity_2m"),
		precipitation_mm: numberValue(value.precipitation, "precipitation"),
		rain_mm: numberValue(value.rain, "rain"),
		wind_speed_kmh: numberValue(value.wind_speed_10m, "wind_speed_10m"),
		weather_code: code,
		summary: weatherSummary(code, lang),
	};
}

function dailyWeather(daily: unknown, lang: string): Record<string, unknown>[] {
	const value = objectValue(daily);
	const dates = arrayValue(value.time);
	return dates.map((date, index) => {
		const code = numberAt(value.weather_code, index);
		return {
			date: String(date),
			relative_day_index: index,
			relative_day_zh: relativeDayZh(index),
			relative_day_en: relativeDayEn(index),
			temperature_max_c: numberAt(value.temperature_2m_max, index),
			temperature_min_c: numberAt(value.temperature_2m_min, index),
			precipitation_probability_max_percent: numberAt(value.precipitation_probability_max, index),
			precipitation_sum_mm: numberAt(value.precipitation_sum, index),
			weather_code: code,
			summary: weatherSummary(code, lang),
		};
	});
}

function relativeDayZh(index: number): string {
	if (index === 0) return "今天";
	if (index === 1) return "明天";
	if (index === 2) return "后天";
	if (index === 3) return "大后天";
	return `${index}天后`;
}

function relativeDayEn(index: number): string {
	if (index === 0) return "today";
	if (index === 1) return "tomorrow";
	if (index === 2) return "day_after_tomorrow";
	return `${index}_days_later`;
}

function getCached<T>(
	fileName: string,
	memoryCache: Map<string, CacheEntry<T>>,
	key: string,
	ttlMs: number,
	options: WeatherCoreOptions,
): T | null {
	const now = nowMs(options);
	const memoryEntry = memoryCache.get(key);
	if (memoryEntry && now - memoryEntry.savedAt <= ttlMs) return memoryEntry.data;

	const fileCache = loadCache(fileName, options);
	const fileEntry = fileCache[key];
	if (!fileEntry || typeof fileEntry.saved_at !== "number") return null;
	if (now - fileEntry.saved_at > ttlMs) return null;
	memoryCache.set(key, { savedAt: fileEntry.saved_at, data: fileEntry.data as T });
	return fileEntry.data as T;
}

function setCached<T>(
	fileName: string,
	memoryCache: Map<string, CacheEntry<T>>,
	key: string,
	data: T,
	options: WeatherCoreOptions,
): void {
	const savedAt = nowMs(options);
	memoryCache.set(key, { savedAt, data });
	const fileCache = loadCache(fileName, options);
	fileCache[key] = { saved_at: savedAt, data };
	saveCache(fileName, fileCache, options);
}

function loadCache(fileName: string, options: WeatherCoreOptions): Record<string, { saved_at: number; data: unknown }> {
	const path = cachePath(fileName, options);
	if (!path || !existsSync(path)) return {};
	try {
		const data = JSON.parse(readFileSync(path, "utf-8"));
		return data && typeof data === "object" && !Array.isArray(data) ? data : {};
	} catch {
		return {};
	}
}

function saveCache(fileName: string, data: Record<string, unknown>, options: WeatherCoreOptions): void {
	const path = cachePath(fileName, options);
	if (!path) return;
	mkdirSync(options.cacheDir as string, { recursive: true });
	const tmpPath = `${path}.tmp`;
	writeFileSync(tmpPath, JSON.stringify(data, null, 0), "utf-8");
	renameSync(tmpPath, path);
}

function cachePath(fileName: string, options: WeatherCoreOptions): string | null {
	return options.cacheDir ? join(options.cacheDir, fileName) : null;
}

function cacheMeta(type: "geocode" | "forecast", hit: boolean): CacheMeta {
	return {
		hit,
		type,
		ttl_seconds: Math.round((type === "geocode" ? GEOCODE_TTL_MS : FORECAST_TTL_MS) / 1000),
	};
}

function requireText(value: unknown, name: string): string {
	const text = String(value ?? "").trim();
	if (!text) throw new Error(`${name} is required`);
	return text;
}

function normalizeCountryCode(value: string | undefined): string {
	return String(value ?? "").trim().toUpperCase();
}

function normalizeLang(value: string | undefined): string {
	return String(value || "zh").startsWith("en") ? "en" : "zh";
}

function stableKey(value: Record<string, unknown>): string {
	return JSON.stringify(Object.fromEntries(Object.entries(value).sort(([a], [b]) => a.localeCompare(b))));
}

function roundForCache(value: number): number {
	return Math.round(value * 10_000) / 10_000;
}

function objectValue(value: unknown): Record<string, unknown> {
	return value && typeof value === "object" ? (value as Record<string, unknown>) : {};
}

function arrayValue(value: unknown): unknown[] {
	return Array.isArray(value) ? value : [];
}

function numberValue(value: unknown, name: string): number {
	if (typeof value !== "number" || Number.isNaN(value)) throw new Error(`missing weather field: ${name}`);
	return value;
}

function numberAt(value: unknown, index: number): number | null {
	const items = arrayValue(value);
	const item = items[index];
	return typeof item === "number" && !Number.isNaN(item) ? item : null;
}

function nowMs(options: WeatherCoreOptions): number {
	return options.nowMs ? options.nowMs() : Date.now();
}

function nowText(options: WeatherCoreOptions): string {
	return options.nowText ? options.nowText() : new Date().toISOString();
}
