// 安全轻量 Markdown 渲染（零外部依赖）：
// 1. 先转义 HTML，再提取代码块/行内代码占位，防止正则串染或 XSS 注入
// 2. 仅放行 https:// / http:// / mailto: 外链，其余协议退化为纯文本
// 3. 支持表格、任务列表、标题定位锚点（与后端 extract_outline 序号对齐）、[[双链]]、RAG [n] 引用角标

const ESC_MAP = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }

export function escHtml(s) {
  return String(s ?? '').replace(/[&<>"]/g, (c) => ESC_MAP[c] || c)
}

function inlineFormat(text, opts, codeTokens) {
  let s = text
  // 行内代码占位，避免内部的 *, [], _ 被二次格式化
  s = s.replace(/`([^`\n]+)`/g, (_, code) => {
    const idx = codeTokens.length
    codeTokens.push(`<code>${code}</code>`)
    return `\u0001IC${idx}\u0001`
  })
  // [[target|alias]] 与 [[target]] 双链
  s = s.replace(/\[\[([^\]|\n]+?)(?:\|([^\]\n]+?))?\]\]/g, (_, target, alias) => {
    const raw = target.trim()
    const label = (alias || raw).trim()
    return `<a href="#" class="fb-wikilink" data-wikilink="${raw}">${label}</a>`
  })
  // 安全 Markdown 链接：先保留 [text](url) 避免被当作引用标
  const linkTokens = []
  s = s.replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, (_, label, url) => {
    const idx = linkTokens.length
    if (/^(https?:\/\/|mailto:)/i.test(url)) {
      linkTokens.push(`<a href="${url}" data-ext-link="1">${label}</a>`)
    } else {
      linkTokens.push(`${label} (${url})`)
    }
    return `\u0001LN${idx}\u0001`
  })
  // 粗体 / 斜体 / 删除线
  s = s.replace(/\*\*(.+?)\*\*/g, '<b>$1</b>')
  s = s.replace(/(^|[^*])\*([^*\n]+)\*/g, '$1<i>$2</i>')
  s = s.replace(/~~(.+?)~~/g, '<del>$1</del>')
  // RAG [1] / [1, 2] 引用角标
  if (opts.citations || (opts.maxCite && opts.maxCite > 0)) {
    const maxC = Number(opts.maxCite) || 32
    s = s.replace(/\[(\d{1,2}(?:\s*[,，]\s*\d{1,2})*)\]/g, (full, nums) => {
      const parts = nums.split(/[,，]/).map((n) => parseInt(n.trim(), 10)).filter((n) => n >= 1 && n <= maxC)
      if (!parts.length) return full
      return parts.map((n) => `<button type="button" class="fb-cite-pill" data-cite-idx="${n}">[${n}]</button>`).join('')
    })
  }
  s = s.replace(/\u0001LN(\d+)\u0001/g, (_, i) => linkTokens[Number(i)] || '')
  s = s.replace(/\u0001IC(\d+)\u0001/g, (_, i) => codeTokens[Number(i)] || '')
  return s
}

function isTableRow(line) {
  return /^\s*\|.+\|\s*$/.test(line)
}

function isTableSep(line) {
  return /^\s*\|(?:\s*:?-+:?\s*\|)+\s*$/.test(line)
}

function splitCells(line) {
  return line.trim().replace(/^\|/, '').replace(/\|$/, '').split('|').map((c) => c.trim())
}

export function renderMd(src, opts = {}) {
  const escaped = escHtml(src || '').replace(/\r\n/g, '\n')
  const codeBlocks = []
  const codeTokens = []

  // 提取围栏代码块（必须在统计标题序号前提取，保证与后端 extract_outline 一致）
  const withCodePlaceholders = escaped.replace(/```([a-zA-Z0-9_+-]*)\n([\s\S]*?)```|```([\s\S]*?)```/g, (_, lang, body1, body2) => {
    const code = (body1 !== undefined ? body1 : body2) || ''
    const idx = codeBlocks.length
    const langTag = lang ? `<span class="fb-md-lang">${lang}</span>` : '<span></span>'
    const copyLabel = opts.copyLabel || 'Copy'
    codeBlocks.push(
      `<div class="fb-md-codewrap">` +
      `<div class="fb-md-codebar">${langTag}<button type="button" class="fb-md-copy" data-copy-code="${idx}">${copyLabel}</button></div>` +
      `<pre class="md-code">${code.replace(/\n$/, '')}</pre>` +
      `<textarea class="fb-md-raw" hidden>${code}</textarea>` +
      `</div>`
    )
    return `\n\u0002CB${idx}\u0002\n`
  })

  const lines = withCodePlaceholders.split('\n')
  const out = []
  let headingIdx = 0
  let i = 0

  while (i < lines.length) {
    const line = lines[i]
    const trimmed = line.trim()

    if (!trimmed) {
      i += 1
      continue
    }

    const cbMatch = trimmed.match(/^\u0002CB(\d+)\u0002$/)
    if (cbMatch) {
      out.push(codeBlocks[Number(cbMatch[1])] || '')
      i += 1
      continue
    }

    // 标题 # ~ ######
    const hMatch = line.match(/^(#{1,6})\s+(.+)$/)
    if (hMatch) {
      const level = hMatch[1].length
      const content = inlineFormat(hMatch[2].trim(), opts, codeTokens)
      out.push(`<h${level} data-heading-idx="${headingIdx}">${content}</h${level}>`)
      headingIdx += 1
      i += 1
      continue
    }

    // 分隔线
    if (/^(-{3,}|\*{3,}|_{3,})$/.test(trimmed)) {
      out.push('<hr class="fb-md-hr" />')
      i += 1
      continue
    }

    // 表格（当前行 + 下一行分隔符）
    if (i + 1 < lines.length && isTableRow(line) && isTableSep(lines[i + 1])) {
      const headers = splitCells(line)
      i += 2
      const rows = []
      while (i < lines.length && isTableRow(lines[i])) {
        rows.push(splitCells(lines[i]))
        i += 1
      }
      const th = headers.map((c) => `<th>${inlineFormat(c, opts, codeTokens)}</th>`).join('')
      const trs = rows.map((r) =>
        `<tr>${headers.map((_, k) => `<td>${inlineFormat(r[k] ?? '', opts, codeTokens)}</td>`).join('')}</tr>`
      ).join('')
      out.push(`<div class="fb-md-tablewrap"><table class="fb-md-table"><thead><tr>${th}</tr></thead><tbody>${trs}</tbody></table></div>`)
      continue
    }

    // 引用块（转义后以 &gt; 开头）
    if (/^&gt;\s?/.test(line)) {
      const qLines = []
      while (i < lines.length && /^&gt;\s?/.test(lines[i])) {
        qLines.push(inlineFormat(lines[i].replace(/^&gt;\s?/, ''), opts, codeTokens))
        i += 1
      }
      out.push(`<blockquote class="fb-md-quote">${qLines.join('<br/>')}</blockquote>`)
      continue
    }

    // 无序/任务列表
    if (/^\s*[-*+]\s+/.test(line)) {
      const items = []
      while (i < lines.length && /^\s*[-*+]\s+/.test(lines[i])) {
        const rawItem = lines[i].replace(/^\s*[-*+]\s+/, '')
        const taskDone = rawItem.match(/^\[([xX ])\]\s+(.*)$/)
        if (taskDone) {
          const checked = taskDone[1].toLowerCase() === 'x'
          items.push(`<li class="fb-md-task"><span class="fb-md-chk ${checked ? 'is-done' : ''}">${checked ? '✓' : ''}</span>${inlineFormat(taskDone[2], opts, codeTokens)}</li>`)
        } else {
          items.push(`<li>${inlineFormat(rawItem, opts, codeTokens)}</li>`)
        }
        i += 1
      }
      out.push(`<ul class="fb-md-list">${items.join('')}</ul>`)
      continue
    }

    // 有序列表
    if (/^\s*\d+\.\s+/.test(line)) {
      const items = []
      while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) {
        const rawItem = lines[i].replace(/^\s*\d+\.\s+/, '')
        items.push(`<li>${inlineFormat(rawItem, opts, codeTokens)}</li>`)
        i += 1
      }
      out.push(`<ol class="fb-md-list">${items.join('')}</ol>`)
      continue
    }

    // 普通段落（连续非空、非块语法行合并）
    const pLines = []
    while (
      i < lines.length &&
      lines[i].trim() &&
      !/^\u0002CB\d+\u0002$/.test(lines[i].trim()) &&
      !/^#{1,6}\s+/.test(lines[i]) &&
      !/^&gt;\s?/.test(lines[i]) &&
      !/^\s*[-*+]\s+/.test(lines[i]) &&
      !/^\s*\d+\.\s+/.test(lines[i]) &&
      !(i + 1 < lines.length && isTableRow(lines[i]) && isTableSep(lines[i + 1])) &&
      !/^(-{3,}|\*{3,}|_{3,})$/.test(lines[i].trim())
    ) {
      pLines.push(inlineFormat(lines[i], opts, codeTokens))
      i += 1
    }
    out.push(`<p class="fb-md-p">${pLines.join('<br/>')}</p>`)
  }

  return out.join('\n')
}

export async function onMdClick(e, handlers = {}) {
  const copyBtn = e.target?.closest?.('[data-copy-code]')
  if (copyBtn) {
    e.preventDefault()
    const wrap = copyBtn.closest('.fb-md-codewrap')
    const raw = wrap?.querySelector('.fb-md-raw')?.value ?? wrap?.querySelector('pre')?.textContent ?? ''
    try {
      await navigator.clipboard?.writeText(raw)
      const prev = copyBtn.textContent
      copyBtn.textContent = handlers.copiedText || '✓'
      setTimeout(() => { copyBtn.textContent = prev || 'Copy' }, 1400)
    } catch (_) {
      /* 无剪贴板权限时静默跳过 */
    }
    return true
  }

  const cite = e.target?.closest?.('[data-cite-idx]')
  if (cite) {
    e.preventDefault()
    const idx = Number(cite.getAttribute('data-cite-idx'))
    if (idx && handlers.onCite) handlers.onCite(idx)
    return true
  }

  const wiki = e.target?.closest?.('a[data-wikilink]')
  if (wiki) {
    e.preventDefault()
    const target = wiki.getAttribute('data-wikilink')
    if (target && handlers.onWikilink) handlers.onWikilink(target)
    return true
  }

  const a = e.target?.closest?.('a[data-ext-link]')
  if (a) {
    e.preventDefault()
    const href = a.getAttribute('href')
    if (href && handlers.onOpenUrl) handlers.onOpenUrl(href)
    return true
  }
  return false
}
