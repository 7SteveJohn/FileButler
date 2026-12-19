// 三套主题：清新自然 / 静谧靛蓝 / 暗色科技
// naive: Naive UI themeOverrides；vars: 注入根节点的 CSS 变量
//
// 设计原则（对齐成熟桌面产品的克制风格）：
// - 中性色打底，主色只做点缀（选中态、主按钮、进度）
// - 分层靠「1px 细边框 + 极轻阴影」，不靠重阴影/重渐变
// - 自绘标题栏颜色与窗口底色一致，和系统融为一体

const FONT = "'Segoe UI Variable Text', 'Segoe UI', 'Microsoft YaHei UI', sans-serif"

// 系统标题栏随主题着色（Win10 深色模式 / Win11 标题栏颜色）——frameless 模式下
// 不再有系统标题栏，保留此字段用于窗口 background_color 与非无边框回退。
export const THEMES = {
  jade: {
    key: 'jade',
    name: '晨纸白',
    desc: '微暖纸白 · 沉稳松石',
    dark: false,
    swatch: 'linear-gradient(135deg,#1f6f54,#2f8c6c)',
    caption: { bg: '#f6f6f3', fg: '#1c1d1b' },
    naive: {
      common: {
        primaryColor: '#1f6f54', primaryColorHover: '#195c45',
        primaryColorPressed: '#144c39', primaryColorSuppl: '#1f6f54',
        successColor: '#1f6f54', infoColor: '#2d58cc',
        warningColor: '#b4690e', errorColor: '#c4314b',
        borderRadius: '8px', borderRadiusSmall: '6px',
        fontFamily: FONT, bodyColor: '#f6f6f3', cardColor: '#ffffff',
        tableHeaderColor: '#fafaf8',
        borderColor: 'rgba(24,24,27,.08)', dividerColor: 'rgba(24,24,27,.07)',
        textColor1: '#18181b', textColor2: '#46474d', textColor3: '#71717a',
        fontWeightStrong: '600',
      },
      Card: { borderRadius: '12px', paddingMedium: '18px 20px', borderColor: 'rgba(24,24,27,.075)' },
      Input: { borderRadius: '8px', color: '#ffffff' },
      Tag: {
        borderRadius: '6px', fontWeight: '500',
        textColorWarning: '#8a5200', textColorError: '#a32037',
        textColorSuccess: '#165a43',
      },
      Menu: {
        borderRadius: '8px', itemHeight: '36px',
        itemColorActive: 'rgba(31,111,84,.10)',
        itemColorActiveHover: 'rgba(31,111,84,.14)',
        itemColorHover: 'rgba(24,24,27,.045)',
      },
      Button: { borderRadiusMedium: '8px', borderRadiusSmall: '7px', borderRadiusTiny: '6px', fontWeight: '500' },
      DataTable: { fontWeightStrong: '600', thPaddingSmall: '8px 12px', tdPaddingSmall: '8px 12px' },
    },
    vars: {
      '--fb-accent': '#1f6f54',
      '--fb-accent-2': '#2f8c6c',
      '--fb-grad': 'linear-gradient(135deg,#246e54 0%,#184f3d 100%)',
      '--fb-logo-shadow': 'rgba(31,111,84,.22)',
      '--fb-titlebar-bg': '#f6f6f3',
      '--fb-titlebar-fg': '#3f403d',
      '--fb-sidebar-bg': '#efefeb',
      '--fb-sidebar-border': 'rgba(24,24,27,.075)',
      '--fb-side-text': '#1c1d1b',
      '--fb-side-text-dim': 'rgba(28,29,27,.62)',
      '--fb-text': '#18181b',
      '--fb-text-dim': 'rgba(24,24,27,.62)',
      '--fb-body-bg': '#f6f6f3',
      '--fb-card-bg': '#ffffff',
      '--fb-border': 'rgba(24,24,27,.08)',
      '--fb-card-shadow': '0 1px 2px rgba(24,24,27,.035), 0 0 0 1px rgba(24,24,27,.03)',
      '--fb-card-hover-shadow': '0 4px 12px rgba(24,24,27,.06), 0 0 0 1px rgba(31,111,84,.16)',
      '--fb-hero-text': '#ffffff',
      '--fb-chip-bg': '#ecece7',
      '--fb-chip-active': '#1f6f54',
      '--fb-thumb-bg': '#f1f1ed',
      '--fb-scroll-thumb': 'rgba(24,24,27,.16)',
      '--fb-scroll-thumb-hover': 'rgba(24,24,27,.28)',
    },
  },

  indigo: {
    key: 'indigo',
    name: '云雾灰',
    desc: '冷调浅灰 · 沉稳钢蓝',
    dark: false,
    swatch: 'linear-gradient(135deg,#2d58cc,#4c74e0)',
    menuInverted: false,
    caption: { bg: '#f3f5f8', fg: '#1e293b' },
    naive: {
      common: {
        primaryColor: '#2d58cc', primaryColorHover: '#2448ad',
        primaryColorPressed: '#1d3b91', primaryColorSuppl: '#2d58cc',
        successColor: '#1f6f54', infoColor: '#2d58cc',
        warningColor: '#b4690e', errorColor: '#c4314b',
        borderRadius: '8px', borderRadiusSmall: '6px',
        fontFamily: FONT, bodyColor: '#f3f5f8', cardColor: '#ffffff',
        tableHeaderColor: '#f8fafc',
        borderColor: 'rgba(15,23,42,.08)', dividerColor: 'rgba(15,23,42,.07)',
        textColor1: '#0f172a', textColor2: '#334155', textColor3: '#64748b',
        fontWeightStrong: '600',
      },
      Card: { borderRadius: '12px', paddingMedium: '18px 20px', borderColor: 'rgba(15,23,42,.075)' },
      Input: { borderRadius: '8px', color: '#ffffff' },
      Tag: {
        borderRadius: '6px', fontWeight: '500',
        textColorWarning: '#8a5200', textColorError: '#a32037',
        textColorSuccess: '#165a43',
      },
      Menu: {
        borderRadius: '8px', itemHeight: '36px',
        itemColorActive: 'rgba(45,88,204,.10)',
        itemColorActiveHover: 'rgba(45,88,204,.14)',
        itemColorHover: 'rgba(15,23,42,.045)',
      },
      Button: { borderRadiusMedium: '8px', borderRadiusSmall: '7px', borderRadiusTiny: '6px', fontWeight: '500' },
      DataTable: { fontWeightStrong: '600', thPaddingSmall: '8px 12px', tdPaddingSmall: '8px 12px' },
    },
    vars: {
      '--fb-accent': '#2d58cc',
      '--fb-accent-2': '#4c74e0',
      '--fb-grad': 'linear-gradient(135deg,#335ed4 0%,#2244a3 100%)',
      '--fb-logo-shadow': 'rgba(45,88,204,.22)',
      '--fb-titlebar-bg': '#f3f5f8',
      '--fb-titlebar-fg': '#334155',
      '--fb-sidebar-bg': '#eaeef4',
      '--fb-sidebar-border': 'rgba(15,23,42,.08)',
      '--fb-side-text': '#0f172a',
      '--fb-side-text-dim': 'rgba(15,23,42,.60)',
      '--fb-text': '#0f172a',
      '--fb-text-dim': 'rgba(15,23,42,.62)',
      '--fb-body-bg': '#f3f5f8',
      '--fb-card-bg': '#ffffff',
      '--fb-border': 'rgba(15,23,42,.08)',
      '--fb-card-shadow': '0 1px 2px rgba(15,23,42,.035), 0 0 0 1px rgba(15,23,42,.03)',
      '--fb-card-hover-shadow': '0 4px 12px rgba(15,23,42,.06), 0 0 0 1px rgba(45,88,204,.18)',
      '--fb-hero-text': '#ffffff',
      '--fb-chip-bg': '#e7ecf4',
      '--fb-chip-active': '#2d58cc',
      '--fb-thumb-bg': '#eef1f6',
      '--fb-scroll-thumb': 'rgba(15,23,42,.16)',
      '--fb-scroll-thumb-hover': 'rgba(15,23,42,.28)',
    },
  },

  cyber: {
    key: 'cyber',
    name: '曜石黑',
    desc: '石墨深灰 · 柔和冰蓝',
    dark: true,
    swatch: 'linear-gradient(135deg,#4f7de8,#2b4ca3)',
    menuInverted: true,
    caption: { bg: '#0e1014', fg: '#b8c0cc' },
    naive: {
      common: {
        primaryColor: '#5b8def', primaryColorHover: '#709df5',
        primaryColorPressed: '#4576db', primaryColorSuppl: '#5b8def',
        successColor: '#3fb68b', infoColor: '#5b8def',
        warningColor: '#e0a24b', errorColor: '#e06377',
        borderRadius: '8px', borderRadiusSmall: '6px',
        fontFamily: FONT, bodyColor: '#0e1014',
        cardColor: '#161920', modalColor: '#1a1e27', popoverColor: '#1d222c',
        tableColor: '#161920', tableHeaderColor: '#191d26',
        borderColor: 'rgba(255,255,255,.075)', dividerColor: 'rgba(255,255,255,.07)',
        textColor1: '#edf0f5', textColor2: '#b3bcc9', textColor3: '#7a8494',
        fontWeightStrong: '600',
      },
      Card: { borderRadius: '12px', paddingMedium: '18px 20px', borderColor: 'rgba(255,255,255,.075)' },
      Input: { borderRadius: '8px', color: '#11141a' },
      Tag: { borderRadius: '6px', fontWeight: '500' },
      Menu: {
        borderRadius: '8px', itemHeight: '36px',
        itemColorActive: 'rgba(91,141,239,.15)',
        itemColorActiveHover: 'rgba(91,141,239,.20)',
        itemColorHover: 'rgba(255,255,255,.05)',
      },
      Button: {
        borderRadiusMedium: '8px', borderRadiusSmall: '7px', borderRadiusTiny: '6px',
        fontWeight: '500',
        textColorPrimary: '#ffffff',
        textColorHoverPrimary: '#ffffff',
        textColorPressedPrimary: '#ffffff',
        textColorFocusPrimary: '#ffffff',
      },
      DataTable: { fontWeightStrong: '600', thPaddingSmall: '8px 12px', tdPaddingSmall: '8px 12px' },
    },
    vars: {
      '--fb-accent': '#5b8def',
      '--fb-accent-2': '#84acf7',
      '--fb-grad': 'linear-gradient(135deg,#263759 0%,#1a2438 100%)',
      '--fb-logo-shadow': 'rgba(91,141,239,.26)',
      '--fb-titlebar-bg': '#0e1014',
      '--fb-titlebar-fg': '#b8c0cc',
      '--fb-sidebar-bg': '#12151b',
      '--fb-sidebar-border': 'rgba(255,255,255,.07)',
      '--fb-side-text': '#e4e8f0',
      '--fb-side-text-dim': 'rgba(228,232,240,.58)',
      '--fb-text': '#edf0f5',
      '--fb-text-dim': 'rgba(237,240,245,.60)',
      '--fb-body-bg': '#0e1014',
      '--fb-card-bg': '#161920',
      '--fb-border': 'rgba(255,255,255,.075)',
      '--fb-card-shadow': '0 1px 2px rgba(0,0,0,.35), inset 0 1px 0 rgba(255,255,255,.03)',
      '--fb-card-hover-shadow': '0 6px 18px rgba(0,0,0,.42), 0 0 0 1px rgba(91,141,239,.22)',
      '--fb-hero-text': '#edf0f5',
      '--fb-chip-bg': '#1d222c',
      '--fb-chip-active': '#5b8def',
      '--fb-thumb-bg': '#141820',
      '--fb-scroll-thumb': 'rgba(255,255,255,.14)',
      '--fb-scroll-thumb-hover': 'rgba(255,255,255,.26)',
    },
  },
}

export function loadThemeKey() {
  const saved = localStorage.getItem('fb_theme')
  // 兼容旧的明暗开关
  if (!saved && localStorage.getItem('fb_dark') === '1') return 'cyber'
  if (saved === AUTO_KEY) return AUTO_KEY
  return THEMES[saved] ? saved : 'jade'
}

export function saveThemeKey(key) {
  localStorage.setItem('fb_theme', key)
}

// ---------- 跟随系统深浅色 ----------
// 保存的 key 可以为 'auto'：亮色解析为 jade，暗色解析为 cyber
export const AUTO_KEY = 'auto'

const media = typeof window !== 'undefined' && window.matchMedia
  ? window.matchMedia('(prefers-color-scheme: dark)')
  : null

export function systemPrefersDark() {
  return media ? media.matches : false
}

export function onSystemThemeChange(cb) {
  if (media && media.addEventListener) media.addEventListener('change', cb)
}

export function resolveThemeKey(key, sysDark = systemPrefersDark()) {
  if (key === AUTO_KEY) return sysDark ? 'cyber' : 'jade'
  return THEMES[key] ? key : 'jade'
}

// 文件类别 → 徽章色相（低饱和 HSL，供扩展名徽章等使用）
export const CATEGORY_HUES = {
  文档: 226, 图片: 152, 视频: 268, 音频: 28, 压缩包: 18,
  安装包: 205, 代码: 174, 数据: 196, 字体: 320, 其他: 220,
}
