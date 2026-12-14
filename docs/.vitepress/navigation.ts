const REPO = "https://github.com/Chang-LeHung/zettcode";

const translations = {
  en: {
    groups: {
      start: "Start",
      terminal: "Terminal & Workflows",
      harnesses: "External Harnesses",
      multiAgent: "Multi-Agent & Remote",
      config: "Configuration & Models",
      extend: "Extend & Plugins",
      help: "Help",
    },
    pages: {
      index: "Guide overview",
      "getting-started": "Getting started",
      workflows: "Key workflows",
      "terminal/commands": "Commands & @ mentions",
      "terminal/sessions": "Sessions & rewind",
      "terminal/approvals": "Approvals & sandbox",
      "terminal/code-review": "Code review",
      "terminal/harness": "JIT harness",
      "terminal/shortcuts": "Shortcuts & power tips",
      "external-harnesses/index": "Overview",
      "external-harnesses/foreground": "Foreground sessions",
      "external-harnesses/background": "Background & gateway bots",
      "multi-agent/daemons": "Background agents",
      "multi-agent/swarm": "Swarm task groups",
      "multi-agent/messaging": "Messaging & groups",
      "multi-agent/gateway": "Web gateway & Graph",
      "multi-agent/clients": "Desktop, mobile & editors",
      "config/index": "Setup & diagnostics",
      "config/models": "Models & providers",
      "config/context-and-usage": "Context & token usage",
      "config/instructions-memory": "Instructions & memory",
      "config/themes-and-ui": "Themes, status line & pets",
      "config/reference": "Configuration reference",
      "extend/skills-and-mcp": "Skills & MCP",
      "extend/plugins": "Using plugins",
      "extend/plugin-quickstart": "Plugin quickstart",
      "extend/plugin-guides": "Plugin guides",
      "extend/plugin-reference": "Plugin API reference",
      faq: "FAQ & troubleshooting",
    },
    sdk: {
      menu: "SDK",
      groups: ["Get started", "Guides", "Examples & reference"],
      pages: {
        index: "Overview",
        quickstart: "Quickstart",
        concepts: "Core concepts",
        client: "Client & configuration",
        running: "Running prompts",
        events: "Streaming events",
        approvals: "Approvals & questions",
        sessions: "Sessions",
        usage: "Usage & health",
        errors: "Errors & timeouts",
        cookbook: "Cookbook",
        reference: "API reference",
      },
    },
    server: {
      menu: "Server",
      groups: ["Get started", "Reference"],
      pages: { index: "Overview", api: "HTTP API", events: "Event stream" },
    },
    clients: {
      menu: "Server & Clients",
      httpServer: "HTTP server",
      vscode: "VS Code extension",
      typescript: "TypeScript client",
      apps: "Desktop, mobile & Zed",
      group: "In the editor",
      clientGroup: "Client library",
    },
    nav: {
      quickstart: "Quickstart",
      guide: "Guide",
      extend: "Plugins & Extend",
    },
    edit: "Edit this page on GitHub",
    license: "Released under the MIT license.",
    footer: "ZettCode",
    prev: "Previous",
    next: "Next",
    outline: "On this page",
    updated: "Last updated",
    top: "Back to top",
    menu: "Guide menu",
    appearance: "Appearance",
    light: "Switch to light theme",
    dark: "Switch to dark theme",
    language: "Change language",
    notFound: "Page not found",
    quote: "This page may have moved. Head back to the guide overview to find it.",
    back: "Back to the guide",
  },
  zh: {
    groups: {
      start: "开始",
      terminal: "终端与核心工作流",
      harnesses: "外部引擎集成",
      multiAgent: "多智能体与多端协同",
      config: "配置与模型",
      extend: "扩展与插件开发",
      help: "帮助",
    },
    pages: {
      index: "指南总览",
      "getting-started": "快速开始",
      workflows: "核心工作流实战",
      "terminal/commands": "命令与 @ 引用",
      "terminal/sessions": "会话与回退",
      "terminal/approvals": "审批与安全沙箱",
      "terminal/code-review": "代码评审闭环",
      "terminal/harness": "JIT harness",
      "terminal/shortcuts": "快捷键与效率技巧",
      "external-harnesses/index": "概览",
      "external-harnesses/foreground": "前台会话与命令适配",
      "external-harnesses/background": "后台托管与网关 Bot",
      "multi-agent/daemons": "后台 Agent",
      "multi-agent/swarm": "Swarm 任务组",
      "multi-agent/messaging": "会话通信与群组",
      "multi-agent/gateway": "网页网关与 Graph",
      "multi-agent/clients": "桌面端、手机端与编辑器",
      "config/index": "配置上手与体检",
      "config/models": "模型与服务商",
      "config/context-and-usage": "上下文与 Token 用量",
      "config/instructions-memory": "项目指令与记忆",
      "config/themes-and-ui": "主题、状态栏与宠物",
      "config/reference": "配置全量参考",
      "extend/skills-and-mcp": "Skills 与 MCP",
      "extend/plugins": "使用插件",
      "extend/plugin-quickstart": "插件快速开发",
      "extend/plugin-guides": "插件专题指南",
      "extend/plugin-reference": "插件 API 参考",
      faq: "常见问题与排错",
    },
    sdk: {
      menu: "SDK",
      groups: ["开始", "使用指南", "示例与参考"],
      pages: {
        index: "概览",
        quickstart: "快速上手",
        concepts: "核心概念",
        client: "Client 与配置",
        running: "运行 Prompt",
        events: "事件流",
        approvals: "审批与提问",
        sessions: "会话",
        usage: "用量与体检",
        errors: "错误与超时",
        cookbook: "示例集",
        reference: "API 参考",
      },
    },
    server: {
      menu: "服务器",
      groups: ["开始", "参考"],
      pages: { index: "概览", api: "HTTP API", events: "事件流" },
    },
    clients: {
      menu: "服务与客户端",
      httpServer: "HTTP 服务器",
      vscode: "VS Code 扩展",
      typescript: "TypeScript 客户端",
      apps: "桌面端、手机端与 Zed",
      group: "在编辑器里",
      clientGroup: "客户端库",
    },
    nav: {
      quickstart: "快速开始",
      guide: "使用指南",
      extend: "扩展与插件",
    },
    edit: "在 GitHub 上编辑此页",
    license: "以 MIT 许可证发布。",
    footer: "ZettCode",
    prev: "上一篇",
    next: "下一篇",
    outline: "本页目录",
    updated: "最近更新",
    top: "回到顶部",
    menu: "指南目录",
    appearance: "外观",
    light: "切换到浅色主题",
    dark: "切换到深色主题",
    language: "切换语言",
    notFound: "页面不存在",
    quote: "这一页可能已被移动。回到指南总览，找到下一步。",
    back: "回到指南总览",
  },
};

type GroupKey = keyof typeof translations.en.groups;
type PageSlug = keyof typeof translations.en.pages;

interface SectionDef {
  group: GroupKey;
  collapsed?: boolean;
  pages: PageSlug[];
}

const layout: SectionDef[] = [
  { group: "start", pages: ["index", "getting-started", "workflows"] },
  {
    group: "terminal",
    collapsed: false,
    pages: [
      "terminal/commands",
      "terminal/sessions",
      "terminal/approvals",
      "terminal/code-review",
      "terminal/harness",
      "terminal/shortcuts",
    ],
  },
  {
    group: "harnesses",
    collapsed: false,
    pages: [
      "external-harnesses/index",
      "external-harnesses/foreground",
      "external-harnesses/background",
    ],
  },
  {
    group: "multiAgent",
    collapsed: true,
    pages: [
      "multi-agent/daemons",
      "multi-agent/swarm",
      "multi-agent/messaging",
      "multi-agent/gateway",
      "multi-agent/clients",
    ],
  },
  {
    group: "config",
    collapsed: true,
    pages: [
      "config/index",
      "config/models",
      "config/context-and-usage",
      "config/instructions-memory",
      "config/themes-and-ui",
      "config/reference",
    ],
  },
  {
    group: "extend",
    collapsed: true,
    pages: [
      "extend/skills-and-mcp",
      "extend/plugins",
      "extend/plugin-quickstart",
      "extend/plugin-guides",
      "extend/plugin-reference",
    ],
  },
  { group: "help", pages: ["faq"] },
];

const sdkLayout = [
  { group: 0, pages: ["index", "quickstart", "concepts"] },
  { group: 1, pages: ["client", "running", "events", "approvals", "sessions", "usage", "errors"] },
  { group: 2, pages: ["cookbook", "reference"] },
];

const serverLayout = [
  { group: 0, pages: ["index"] },
  { group: 1, pages: ["api", "events"] },
];

function pageLink(prefix: string, slug: PageSlug): string {
  if (slug === "index") return prefix;
  if (slug.endsWith("/index")) return prefix + slug.slice(0, -"/index".length) + "/";
  return prefix + slug;
}

export function navigation(language: keyof typeof translations) {
  const text = translations[language];
  const prefix = language === "zh" ? "/zh/guide/" : "/guide/";
  const page = (slug: PageSlug) => ({ text: text.pages[slug], link: pageLink(prefix, slug) });

  const sdkText = text.sdk;
  const sdkPrefix = language === "zh" ? "/zh/sdk/" : "/sdk/";
  const sdkPage = (slug: string) => ({
    text: sdkText.pages[slug as keyof typeof sdkText.pages],
    link: slug === "index" ? sdkPrefix : sdkPrefix + slug,
  });
  const sdkSidebar = sdkLayout.map(({ group, pages }) => ({
    text: sdkText.groups[group],
    items: pages.map(sdkPage),
  }));

  const serverText = text.server;
  const serverPrefix = language === "zh" ? "/zh/server/" : "/server/";
  const serverPage = (slug: string) => ({
    text: serverText.pages[slug as keyof typeof serverText.pages],
    link: slug === "index" ? serverPrefix : serverPrefix + slug,
  });
  const serverSidebar = serverLayout.map(({ group, pages }) => ({
    text: serverText.groups[group],
    items: pages.map(serverPage),
  }));

  const vscodePrefix = language === "zh" ? "/zh/vscode/" : "/vscode/";
  const typescriptPrefix = language === "zh" ? "/zh/typescript/" : "/typescript/";
  const vscodeSidebar = [{ text: text.clients.group, items: [{ text: text.clients.vscode, link: vscodePrefix }] }];
  const typescriptSidebar = [
    { text: text.clients.clientGroup, items: [{ text: text.clients.typescript, link: typescriptPrefix }] },
  ];

  const sidebar = layout.map(({ group, collapsed, pages }) => ({
    text: text.groups[group],
    ...(collapsed !== undefined ? { collapsed } : {}),
    items: pages.map(page),
  }));

  return {
    nav: [
      { text: text.nav.quickstart, link: prefix + "getting-started" },
      {
        text: text.nav.guide,
        link: prefix,
        activeMatch: `^${prefix}(?!(getting-started|extend/))`,
      },
      {
        text: text.nav.extend,
        link: prefix + "extend/plugins",
        activeMatch: `^${prefix}extend/`,
      },
      { text: sdkText.menu, link: sdkPrefix, activeMatch: `^${sdkPrefix}` },
      {
        text: text.clients.menu,
        activeMatch: `^(${serverPrefix}|${vscodePrefix}|${typescriptPrefix})`,
        items: [
          { text: text.clients.httpServer, link: serverPrefix },
          { text: text.clients.typescript, link: typescriptPrefix },
          { text: text.clients.vscode, link: vscodePrefix },
          { text: text.clients.apps, link: prefix + "multi-agent/clients" },
        ],
      },
    ],
    sidebar: {
      [prefix]: sidebar,
      [sdkPrefix]: sdkSidebar,
      [serverPrefix]: serverSidebar,
      [vscodePrefix]: vscodeSidebar,
      [typescriptPrefix]: typescriptSidebar,
    },
    editLink: { pattern: `${REPO}/edit/main/docs/:path`, text: text.edit },
    footer: { message: text.license, copyright: text.footer },
    docFooter: { prev: text.prev, next: text.next },
    outline: { label: text.outline, level: [2, 3] as [number, number] },
    lastUpdated: { text: text.updated, formatOptions: { dateStyle: "medium" as const } },
    returnToTopLabel: text.top,
    sidebarMenuLabel: text.menu,
    darkModeSwitchLabel: text.appearance,
    lightModeSwitchTitle: text.light,
    darkModeSwitchTitle: text.dark,
    langMenuLabel: text.language,
    notFound: { title: text.notFound, quote: text.quote, linkText: text.back, link: prefix },
  };
}
