import z from "@deepseek-ai/schemastery";
// src/config.ts
/**
* XR 设置(品牌与外观)配置(schemastery;Plugins 行详情页的表单字段来源)。
* 全部 volatile:浏览器半经 settings 镜像实时应用(见 client/)。
*/
const Config = z.object({
	topBar: z.boolean().volatile().default(true).description("Top brand gradient bar"),
	themePreset: z.union([
		"blue-pink",
		"blue",
		"mono"
	]).volatile().default("blue-pink").description("Theme preset: blue-pink / blue / mono"),
	newSessionStyle: z.union(["gradient", "flat"]).volatile().default("gradient").description("New-session button: gradient / flat"),
	brandTitle: z.string().volatile().default("XR-Harness").description("Product title"),
	brandName: z.string().volatile().default("自变量机器人 XR-Harness").description("Sidebar brand name (empty = text hidden)"),
	slogan: z.string().volatile().default("让世界成为因变量").description("Brand slogan (subtitle under the brand row)"),
	heroHeadline: z.string().max(120).volatile().default("").description("Home headline (empty = use brand slogan)"),
	heroShowBadge: z.boolean().volatile().default(true).description("Show the home badge"),
	heroBadgeText: z.string().max(32).volatile().default("").description("Home badge text (empty = localized preview label)"),
	heroBackground: z.union(["interactive", "static", "off"]).volatile().default("interactive").description("Home background: soft animation / static / off"),
	heroBackgroundUrl: z.string().volatile().default("").description("Custom home image URL (empty = animated tiles)"),
	heroBackgroundOpacity: z.number().min(0).max(25).step(1).volatile().default(13).description("Home background opacity (0–25%)"),
	logoUrl: z.string().volatile().default("").description("Custom logo image URL (empty = XR letter mark)"),
	sidebarSide: z.union(["left", "right"]).volatile().default("right").description("Sidebar side: left / right"),
	contentWidth: z.union([
		"auto",
		"narrow",
		"wide",
		"full"
	]).volatile().default("auto").description("Chat content width: auto / narrow 760 / wide 920 / full 1120 (px)")
});
// src/index.ts
/** Host plugin body — configuration is consumed by the browser half. */
function apply() {}
export { Config, apply };
