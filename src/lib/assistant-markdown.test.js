import { expect, it } from 'vitest'
import { renderAssistantMarkdown } from './assistant-markdown.js'

it('renders the markers the transcript used to print as typed', () => {
  expect(renderAssistantMarkdown('**Design UI** is overdue'))
    .toBe('<p><strong>Design UI</strong> is overdue</p>')
  expect(renderAssistantMarkdown('- first\n- second'))
    .toBe('<ul><li>first</li><li>second</li></ul>')
  expect(renderAssistantMarkdown('1. first\n2. second'))
    .toBe('<ol><li>first</li><li>second</li></ol>')
  expect(renderAssistantMarkdown('### Week 1')).toBe('<h3>Week 1</h3>')
})

it('keeps a sentence and the list under it as separate blocks', () => {
  // The shape Zuri's own answers take: a lead-in, then the items.
  expect(renderAssistantMarkdown('Two are overdue:\n- Design UI\n- create website UI'))
    .toBe('<p>Two are overdue:</p><ul><li>Design UI</li><li>create website UI</li></ul>')
})

it('restarts the list tag when the kind of list changes', () => {
  expect(renderAssistantMarkdown('- bullet\n1. number'))
    .toBe('<ul><li>bullet</li></ul><ol><li>number</li></ol>')
})

it('leaves code spans literal so markup inside them survives', () => {
  expect(renderAssistantMarkdown('use `**not bold**` here'))
    .toBe('<p>use <code>**not bold**</code> here</p>')
  expect(renderAssistantMarkdown('`<script>alert(1)</script>`'))
    .toBe('<p><code>&lt;script&gt;alert(1)&lt;/script&gt;</code></p>')
})

it('escapes everything the model writes, so it cannot introduce markup', () => {
  expect(renderAssistantMarkdown('<img src=x onerror=alert(1)>'))
    .toBe('<p>&lt;img src=x onerror=alert(1)&gt;</p>')
  expect(renderAssistantMarkdown('a & b')).toBe('<p>a &amp; b</p>')
  // Text that already looks like an entity stays text: the ampersand it is
  // written with is escaped in turn, so no pass can resolve it back into a tag.
  const written = renderAssistantMarkdown('&lt;b&gt;**x**')
  expect(written).toBe('<p>&amp;lt;b&amp;gt;<strong>x</strong></p>')
  expect(written).not.toContain('<b>')
})

it('only builds a link out of an explicit markdown link', () => {
  expect(renderAssistantMarkdown('see [the plan](https://example.com/plan)'))
    .toBe('<p>see <a href="https://example.com/plan">the plan</a></p>')
  // A javascript: target is never a link, so it stays inert text.
  expect(renderAssistantMarkdown('[x](javascript:alert(1))'))
    .toBe('<p>[x](javascript:alert(1))</p>')
})

it('keeps a lone asterisk out of the emphasis pass', () => {
  expect(renderAssistantMarkdown('2 * 3 = 6')).toBe('<p>2 * 3 = 6</p>')
  expect(renderAssistantMarkdown('*italic*')).toBe('<p><em>italic</em></p>')
})

it('collapses runs of blank lines and trims each line', () => {
  expect(renderAssistantMarkdown('one\n\n\n\n   two   ')).toBe('<p>one</p><p>two</p>')
})

it('returns nothing for empty input', () => {
  expect(renderAssistantMarkdown('')).toBe('')
  expect(renderAssistantMarkdown('   \n  ')).toBe('')
  expect(renderAssistantMarkdown(undefined)).toBe('')
})

it('draws a table rather than showing its pipes', () => {
  expect(renderAssistantMarkdown('| Task | Owner |\n|---|---:|\n| **Review** | Greg |'))
    .toBe('<div class="ai-table-scroll"><table><thead><tr><th>Task</th><th style="text-align:right">Owner</th></tr></thead><tbody><tr><td><strong>Review</strong></td><td style="text-align:right">Greg</td></tr></tbody></table></div>')
})

it('reads a table written without outer pipes, between sentences', () => {
  const html = renderAssistantMarkdown('Here:\nBucket | Tasks\n--- | ---\nGeneral | 22\n\nDone.')
  expect(html).toContain('<p>Here:</p><div class="ai-table-scroll">')
  expect(html).toContain('<td>General</td><td>22</td>')
  expect(html).toContain('</table></div><p>Done.</p>')
})

it('keeps every row as wide as the header and honours a line break in a cell', () => {
  const html = renderAssistantMarkdown('| A | B |\n|---|---|\n| one |\n| x<br>y | b \\| c | d |')
  expect(html).toContain('<tr><td>one</td><td></td></tr>')
  expect(html).toContain('<tr><td>x<br>y</td><td>b | c | d</td></tr>')
})

it('cannot be used to introduce markup through a table cell', () => {
  expect(renderAssistantMarkdown('| A |\n|---|\n| <img src=x> |')).toContain('<td>&lt;img src=x&gt;</td>')
})

it('leaves a sentence with a pipe in it as a sentence', () => {
  expect(renderAssistantMarkdown('either | or')).toBe('<p>either | or</p>')
})

it('nests an indented list under the item above it', () => {
  expect(renderAssistantMarkdown('- Greg\n  - Review\n  - Test\n- Dana'))
    .toBe('<ul><li>Greg<ul><li>Review</li><li>Test</li></ul></li><li>Dana</li></ul>')
})

it('keeps numbering across a blank line and keeps indented detail with its item', () => {
  expect(renderAssistantMarkdown('1. first\n   more\n\n2. second'))
    .toBe('<ol><li>first<br>more</li></ol><ol start="2"><li>second</li></ol>')
})

it('sets a quotation apart', () => {
  expect(renderAssistantMarkdown('> quoted\n> still quoted\n\nafter'))
    .toBe('<blockquote><p>quoted<br>still quoted</p></blockquote><p>after</p>')
})
