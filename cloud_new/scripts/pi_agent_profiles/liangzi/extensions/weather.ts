import { defineTool, type ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { Type } from "typebox";

import { queryWeather, safeDays } from "./weather_core.js";

const weatherTool = defineTool({
	name: "weather_query",
	label: "Weather Query",
	description: "Query current weather and short-term forecast using Open-Meteo.",
	promptSnippet: "Query real weather by city or place name",
	promptGuidelines: [
		"Use weather_query before answering weather, rain, temperature, wind, humidity, umbrella, or forecast questions.",
		"Answer from the weather_query result only. Do not invent realtime weather.",
		"Use daily[].relative_day_zh to choose 今天, 明天, 后天, or 大后天. Do not guess from array order.",
	],
	parameters: Type.Object({
		location: Type.String({ description: "City or place name, for example 深圳" }),
		days: Type.Optional(Type.Number({ description: "Forecast days, 1 to 7" })),
		lang: Type.Optional(Type.String({ description: "zh or en" })),
		country_code: Type.Optional(Type.String({ description: "Optional ISO country or region code, for example CN, TW, JP" })),
		no_cache: Type.Optional(Type.Boolean({ description: "Disable local weather cache for this request" })),
	}),
	async execute(_toolCallId, params) {
		const result = await queryWeather(
			{
				location: params.location,
				days: safeDays(params.days),
				lang: params.lang,
				countryCode: params.country_code,
				useCache: params.no_cache !== true,
			},
			{ cacheDir: process.env.PIXEL_SOUL_WEATHER_CACHE_DIR },
		);
		return {
			content: [{ type: "text", text: JSON.stringify(result) }],
			details: result,
		};
	},
});

export default function (pi: ExtensionAPI) {
	pi.registerTool(weatherTool);
}
