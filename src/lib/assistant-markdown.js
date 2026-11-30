// Zuri answers in markdown, and the transcript used to print the markers as
// typed - a reply arrived as "**Design UI**" and "- item" rather than bold text
// and a list.
//
// This renders the subset the model actually writes: headings, ordered and
// unordered lists (nested by indentation), tables, quotes, bold, italic, inline
// code, links and rules. Everything is escaped on the way in, so the only markup
// that can reach the page is markup this file wrote; the caller still runs the
// result through the app's own sanitiser, which is what validates the hrefs it
// produces.
//
// Deliberately not a markdown implementation: no raw HTML passthrough. Anything
// the model writes that is not one of the shapes above comes out as the text it
// is.

const ESCAPES = {
  '&': '&amp;',
  '<': '&lt;',
  '>': '&gt;',
  '"': '&quot;',
  "'": '&#39;',
}

const escapeHtml = value => String(value).replace(/[&<>"']/g, character => ESCAPES[character])

// Inline spans, applied to text that has already been escaped.
function renderInline(text) {
  // Code first: backticked content is literal, so nothing else may rewrite it.
  // It is parked behind a placeholder and restored once the other spans are done.
  const codeSpans = []
  let output = escapeHtml(text).replace(/`([^`\n]+)`/g, (_, code) => {
    codeSpans.push(code)
    return `\u0000${codeSpans.length - 1}\u0000`
  })

  output = output
    .replace(/\[([^\]\n]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2">$1</a>')
    .replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>')
    .replace(/__([^_\n]+)__/g, '<strong>$1</strong>')
    // The leading group keeps a lone asterisk or underscore - a bullet marker,
    // a multiplication sign - from being read as the start of an emphasis span.
    .replace(/(^|[\s([{"'])\*([^*\n]+)\*/g, '$1<em>$2</em>')
    .replace(/(^|[\s([{"'])_([^_\n]+)_/g, '$1<em>$2</em>')

  return output.replace(/\u0000(\d+)\u0000/g, (_, index) => `<code>${codeSpans[Number(index)]}</code>`)
}

function matchesHeading(line) {
  return line.match(/^(#{1,6})\s+(.*)$/)
}

function listItemOf(line) {
  const bullet = line.match(/^[-*•]\s+(.*)$/)
  if (bullet) return { ordered: false, content: bullet[1] }
  const numbered = line.match(/^(\d+)[.)]\s+(.*)$/)
  if (numbered) return { ordered: true, number: Number(numbered[1]), content: numbered[2] }
  return null
}

// Items arrive flat with their indentation; two or more spaces deeper nests
// under the item above.
function renderList(items) {
  let html = ''
  const open = []
  const start = item => {
    const tag = item.ordered ? 'ol' : 'ul'
    // A list the model broke with a blank line carries on from its own number.
    const from = item.ordered && item.number > 1 ? ` start="${item.number}"` : ''
    html += `<${tag}${from}>`
    open.push({ indent: item.indent, tag })
  }
  const end = () => { html += `</li></${open.pop().tag}>` }
  for (const item of items) {
    while (open.length > 1 && open[open.length - 1].indent - item.indent >= 2) end()
    const level = open[open.length - 1]
    if (!level || item.indent - level.indent >= 2) start(item)
    else if (level.tag !== (item.ordered ? 'ol' : 'ul')) { end(); start(item) }
    else html += '</li>'
    html += `<li>${item.content.join('<br>')}`
  }
  while (open.length) end()
  return html
}

const TABLE_DIVIDER = /^\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?$/

const startsTable = (line, next) => line.includes('|') && next.includes('|') && TABLE_DIVIDER.test(next)

const splitRow = line => line.replace(/^\|/, '').replace(/(?<!\\)\|$/, '').split(/(?<!\\)\|/).map(cell => cell.trim().replace(/\\\|/g, '|'))

// Models break lines inside a cell with <br>, the one tag worth honouring.
const renderCell = text => renderInline(text).replace(/&lt;br\s*\/?&gt;/gi, '<br>')

function renderTable(header, divider, rows) {
  const aligns = splitRow(divider).map(cell => {
    if (!cell.endsWith(':')) return ''
    return cell.startsWith(':') ? 'center' : 'right'
  })
  const columns = splitRow(header)
  const cells = (tag, values) => columns.map((_, index) => {
    const align = aligns[index] ? ` style="text-align:${aligns[index]}"` : ''
    // A row with more cells than the header keeps the extra text in the last one.
    const value = index === columns.length - 1 ? values.slice(index).join(' | ') : values[index] || ''
    return `<${tag}${align}>${renderCell(value)}</${tag}>`
  }).join('')
  const body = rows.map(row => `<tr>${cells('td', splitRow(row))}</tr>`).join('')
  return `<div class="ai-table-scroll"><table><thead><tr>${cells('th', columns)}</tr></thead>${body ? `<tbody>${body}</tbody>` : ''}</table></div>`
}

function renderBlocks(lines) {
  const blocks = []
  let paragraph = []
  let list = null

  const flushParagraph = () => {
    if (!paragraph.length) return
    blocks.push(`<p>${paragraph.map(renderInline).join('<br>')}</p>`)
    paragraph = []
  }
  const flushList = () => {
    if (!list) return
    blocks.push(renderList(list))
    list = null
  }
  const flush = () => {
    flushParagraph()
    flushList()
  }

  for (let index = 0; index < lines.length; index += 1) {
    const line = lines[index].trim()
    const indent = lines[index].length - lines[index].trimStart().length
    if (!line) {
      flush()
      continue
    }

    if (line.startsWith('>')) {
      flush()
      const quoted = []
      while (index < lines.length && lines[index].trim().startsWith('>')) {
        quoted.push(lines[index].trim().replace(/^>\s?/, ''))
        index += 1
      }
      index -= 1
      blocks.push(`<blockquote>${renderBlocks(quoted)}</blockquote>`)
      continue
    }

    const heading = matchesHeading(line)
    if (heading) {
      flush()
      const level = heading[1].length
      blocks.push(`<h${level}>${renderInline(heading[2])}</h${level}>`)
      continue
    }

    if (startsTable(line, (lines[index + 1] || '').trim())) {
      flush()
      const rows = []
      let next = index + 2
      while (next < lines.length && lines[next].includes('|')) {
        rows.push(lines[next].trim())
        next += 1
      }
      blocks.push(renderTable(line, lines[index + 1].trim(), rows))
      index = next - 1
      continue
    }

    if (/^(-{3,}|\*{3,}|_{3,})$/.test(line)) {
      flush()
      blocks.push('<hr>')
      continue
    }

    const item = listItemOf(line)
    if (item) {
      flushParagraph()
      list = list || []
      list.push({ ...item, indent, content: [renderInline(item.content)] })
      continue
    }

    // Indented text under an item belongs to it.
    if (list && indent > list[list.length - 1].indent) {
      list[list.length - 1].content.push(renderInline(line))
      continue
    }

    flushList()
    paragraph.push(line)
  }

  flush()
  return blocks.join('')
}

/**
 * Render assistant prose as HTML. Returns an empty string for empty input.
 * The result is a single string with no whitespace between its tags, so a
 * caller that keeps `white-space: pre-wrap` on the surrounding element does not
 * pick up stray blank lines.
 */
export function renderAssistantMarkdown(value) {
  const text = typeof value === 'string' ? value : ''
  if (!text.trim()) return ''
  return renderBlocks(text.replace(/\r\n?/g, '\n').split('\n'))
}
