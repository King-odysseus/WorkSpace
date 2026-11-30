import React, { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import toast from 'react-hot-toast'
import { fitTextarea } from '../lib/auto-grow.js'
import { MoreHorizontal, AlignCenter, AlignLeft, AlignRight, Bold, Check, ChevronLeft, Code, Copy, Download, FileText, Globe, Grid3X3, HelpCircle, Highlighter, History, IndentDecrease, IndentIncrease, Italic, Link2, List, ListOrdered, Maximize2, MessageSquare, Minus, Paperclip, Plus, Presentation, Redo2, RemoveFormatting, Save, Search, Send, Share2, Sparkles, Strikethrough, Table2, Trash2, Underline, Undo2, Upload, UserRound, X } from 'lucide-react'
import { Card } from './ui/card.jsx'
import { Alert } from './ui/alert.jsx'
import { Button } from './ui/button.jsx'
import { Skeleton, SkeletonGroup } from './ui/skeleton.jsx'
import { AppSelect } from './ui/select.jsx'
import { Dialog, DialogContent, DialogTitle } from './ui/dialog.jsx'
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuSeparator, DropdownMenuTrigger } from './ui/dropdown-menu.jsx'
import LinkedText from './LinkedText.jsx'
import MentionPicker from './MentionPicker.jsx'
import Avatar from './Avatar.jsx'
import FilePreview from './FilePreview.jsx'
import { ConfirmDialog, WorkspaceViewHeading } from './workspace-ui.jsx'
import { renderAssistantMarkdown } from '../lib/assistant-markdown.js'
import { isReplyStream, readReplyStream } from '../lib/assistant-stream.js'
import { AI_STREAM_EVENT, readArriving, setArriving, AI_CHANGED_EVENT, AI_CONTEXT_TURNS, AI_FOLDER_LIMIT, AI_FOLDER_NAME_LIMIT, addFolder, appendTurn, deleteChat as deleteStoredChat, fileOpenChat, loadChats, moveChat as moveStoredChat, openChat as openStoredChat, readAssistantState, readPending, removeFolder, saveChats, setChatBusy, setPending, setUndoable, startNewChat } from '../lib/assistant-history.js'
import { formatDate, formatDateTime, readJsonResponse } from '../lib/workspace-format.js'
import { FORMULA_ERRORS, columnLabel, evaluateSheet } from '../lib/spreadsheet-formulas.js'
// The sanitizer moved to its own module so it can be run in a real browser;
// see the note at the top of that file.
import { cleanHtml, safeUrl } from '../lib/sanitize.js'

const headers = id => ({ 'X-Workspace-Id': String(id) })
const AI_PROVIDERS = [['openai', 'OpenAI'], ['claude', 'Claude'], ['kimi', 'Kimi'], ['deepseek', 'DeepSeek']]
async function csrf(extra = {}) {
  await fetch('/api/auth/csrf/', { credentials: 'include' })
  const token = document.cookie.split('; ').find(value => value.startsWith('csrftoken='))?.split('=')[1] || ''
  return { ...extra, 'X-CSRFToken': token }
}

// Commands whose on/off state the toolbar reflects. execCommand is the engine
// underneath, so queryCommandState is what it can be asked.
const TOGGLE_COMMANDS = ['bold', 'italic', 'underline', 'strikeThrough', 'insertUnorderedList', 'insertOrderedList', 'justifyLeft', 'justifyCenter', 'justifyRight']

function RichEditor({ value, onChange, compact = false, readOnly = false, hideToolbar = false }) {
  const editorRef = useRef(null)
  const [activeFormats, setActiveFormats] = useState({})
  const [inTable, setInTable] = useState(false)
  // The toolbar used to render uncontrolled native <select>s, which kept their
  // own picked value. Combo boxes are controlled, so the picks live here. The
  // command still runs against the editor's selection - command() refocuses the
  // editor first, and onCloseAutoFocus stops the trigger taking focus back.
  const [fontFamily, setFontFamily] = useState('Arial')
  const [fontSize, setFontSize] = useState('3')
  const [blockStyle, setBlockStyle] = useState('p')
  // What we last handed to onChange. cleanHtml normalizes markup, so the value
  // coming back from the parent rarely matches innerHTML byte for byte; without
  // this guard the effect rewrites the DOM mid-keystroke and the caret jumps to
  // the start of the document.
  const lastEmitted = useRef(null)
  const emit = html => { lastEmitted.current = html; onChange(html) }
  useEffect(() => {
    if (!editorRef.current || value === lastEmitted.current) return
    if (editorRef.current.innerHTML !== value) editorRef.current.innerHTML = cleanHtml(value)
  }, [value])

  const selectionInEditor = () => {
    const node = window.getSelection()?.anchorNode
    return Boolean(node && editorRef.current?.contains(node))
  }
  // Reading the state on every selection change is what lets the toolbar show
  // bold as pressed when the caret sits inside bold text, rather than being a
  // row of buttons that never look any different.
  const refreshState = useCallback(() => {
    if (readOnly || hideToolbar || !selectionInEditor()) return
    const next = {}
    TOGGLE_COMMANDS.forEach(command => { try { next[command] = document.queryCommandState(command) } catch { next[command] = false } })
    setActiveFormats(next)
    const node = window.getSelection()?.anchorNode
    const element = node?.nodeType === 1 ? node : node?.parentElement
    setInTable(Boolean(element?.closest('table')))
  }, [readOnly, hideToolbar])
  useEffect(() => {
    if (readOnly || hideToolbar) return undefined
    document.addEventListener('selectionchange', refreshState)
    return () => document.removeEventListener('selectionchange', refreshState)
  }, [refreshState, readOnly, hideToolbar])

  const command = (name, argument = null) => {
    editorRef.current?.focus()
    document.execCommand(name, false, argument)
    emit(editorRef.current?.innerHTML || '')
    refreshState()
  }
  const insertTable = () => {
    editorRef.current?.focus()
    document.execCommand('insertHTML', false, '<table><tbody><tr><td>Cell</td><td>Cell</td></tr><tr><td>Cell</td><td>Cell</td></tr></tbody></table><p><br></p>')
    emit(editorRef.current?.innerHTML || '')
  }

  // Tables used to be a fixed 2x2 that could never grow. These walk the DOM
  // from the caret instead, because execCommand has no table commands at all.
  const currentCell = () => {
    const node = window.getSelection()?.anchorNode
    if (!node || !editorRef.current?.contains(node)) return null
    const element = node.nodeType === 1 ? node : node.parentElement
    return element?.closest('td,th') || null
  }
  const editTable = mutate => {
    const cell = currentCell()
    if (!cell) return
    const row = cell.closest('tr')
    const table = cell.closest('table')
    if (!row || !table) return
    mutate({ cell, row, table, index: [...row.children].indexOf(cell) })
    emit(cleanHtml(editorRef.current?.innerHTML || ''))
  }
  const addTableRow = () => editTable(({ row }) => {
    const fresh = row.cloneNode(true)
    ;[...fresh.children].forEach(node => { node.textContent = '' })
    row.after(fresh)
  })
  const addTableColumn = () => editTable(({ table, index }) => {
    [...table.rows].forEach(tableRow => {
      const fresh = document.createElement(tableRow.cells[index]?.tagName?.toLowerCase() === 'th' ? 'th' : 'td')
      tableRow.cells[index] ? tableRow.cells[index].after(fresh) : tableRow.append(fresh)
    })
  })
  const deleteTableRow = () => editTable(({ row, table }) => { if (table.rows.length > 1) row.remove(); else table.remove() })
  const deleteTableColumn = () => editTable(({ table, index }) => {
    if (table.rows[0]?.cells.length <= 1) { table.remove(); return }
    [...table.rows].forEach(tableRow => tableRow.cells[index]?.remove())
  })

  const addLink = () => {
    const entered = window.prompt('Link URL')
    if (entered === null) return
    const url = safeUrl(entered)
    if (url) command('createLink', url)
    else toast.error('Links must start with http://, https://, mailto:, tel:, or /.')
  }
  const toolbarButton = (label, icon, action, commandName = null) => {
    const pressed = commandName ? Boolean(activeFormats[commandName]) : undefined
    return <button type="button" className={`rich-toolbar-button${pressed ? ' is-active' : ''}`} onMouseDown={event => event.preventDefault()} onClick={action} aria-label={label} aria-pressed={pressed} title={label}>{icon}</button>
  }
  // Counted off the value rather than the DOM so it stays right after an undo
  // or a version restore, both of which replace the content wholesale.
  const wordCount = useMemo(() => {
    const text = (value || '').replace(/<[^>]+>/g, ' ').replace(/&nbsp;/g, ' ').trim()
    return { words: text ? text.split(/\s+/).length : 0, characters: text.length }
  }, [value])

  return <div className={`rich-editor ${compact ? 'is-compact' : ''}`}>
    {!readOnly && !hideToolbar && <div className="rich-toolbar" role="toolbar" aria-label="Text formatting">
      <div className="rich-toolbar-row">
        <div className="rich-toolbar-group"><span>Edit</span>{toolbarButton('Undo', <Undo2 size={15} />, () => command('undo'))}{toolbarButton('Redo', <Redo2 size={15} />, () => command('redo'))}</div>
        <div className="rich-toolbar-group rich-toolbar-font"><span>Font</span><AppSelect className="rich-toolbar-select is-font" onCloseAutoFocus={event => event.preventDefault()} value={fontFamily} onChange={event => { setFontFamily(event.target.value); command('fontName', event.target.value) }} aria-label="Font family"><option value="Arial">Arial</option><option value="Calibri">Calibri</option><option value="Georgia">Georgia</option><option value="Times New Roman">Times New Roman</option><option value="Verdana">Verdana</option></AppSelect><AppSelect className="rich-toolbar-select is-size" onCloseAutoFocus={event => event.preventDefault()} value={fontSize} onChange={event => { setFontSize(event.target.value); command('fontSize', event.target.value) }} aria-label="Font size"><option value="1">10</option><option value="2">12</option><option value="3">14</option><option value="4">18</option><option value="5">24</option><option value="6">32</option><option value="7">48</option></AppSelect></div>
        <div className="rich-toolbar-group"><span>Style</span>{toolbarButton('Bold', <Bold size={15} />, () => command('bold'), 'bold')}{toolbarButton('Italic', <Italic size={15} />, () => command('italic'), 'italic')}{toolbarButton('Underline', <Underline size={15} />, () => command('underline'), 'underline')}{toolbarButton('Strikethrough', <Strikethrough size={15} />, () => command('strikeThrough'), 'strikeThrough')}<label className="rich-color-control" title="Text color"><input type="color" defaultValue="#172033" onChange={event => command('foreColor', event.target.value)} /><span>A</span></label><label className="rich-color-control" title="Highlight color"><input type="color" defaultValue="#fff2a8" onChange={event => command('hiliteColor', event.target.value)} /><Highlighter size={15} /></label></div>
      </div>
      <div className="rich-toolbar-row">
        <div className="rich-toolbar-group"><span>Paragraph</span><AppSelect className="rich-toolbar-select is-block" onCloseAutoFocus={event => event.preventDefault()} value={blockStyle} onChange={event => { setBlockStyle(event.target.value); command('formatBlock', event.target.value) }} aria-label="Paragraph style"><option value="p">Paragraph</option><option value="h1">Title</option><option value="h2">Heading 1</option><option value="h3">Heading 2</option><option value="blockquote">Quote</option><option value="pre">Code</option></AppSelect>{toolbarButton('Bulleted list', <List size={15} />, () => command('insertUnorderedList'), 'insertUnorderedList')}{toolbarButton('Numbered list', <ListOrdered size={15} />, () => command('insertOrderedList'), 'insertOrderedList')}{toolbarButton('Decrease indent', <IndentDecrease size={15} />, () => command('outdent'))}{toolbarButton('Increase indent', <IndentIncrease size={15} />, () => command('indent'))}</div>
        <div className="rich-toolbar-group"><span>Align</span>{toolbarButton('Align left', <AlignLeft size={15} />, () => command('justifyLeft'), 'justifyLeft')}{toolbarButton('Align center', <AlignCenter size={15} />, () => command('justifyCenter'), 'justifyCenter')}{toolbarButton('Align right', <AlignRight size={15} />, () => command('justifyRight'), 'justifyRight')}</div>
        <div className="rich-toolbar-group"><span>Insert</span>{toolbarButton('Add link', <Link2 size={15} />, addLink)}{toolbarButton('Insert table', <Table2 size={15} />, insertTable)}{toolbarButton('Horizontal line', <Minus size={15} />, () => command('insertHorizontalRule'))}{toolbarButton('Code block', <Code size={15} />, () => command('formatBlock', 'pre'))}{toolbarButton('Clear formatting', <RemoveFormatting size={15} />, () => command('removeFormat'))}</div>
      </div>
      {inTable && <div className="rich-toolbar-row rich-table-row">
        <div className="rich-toolbar-group"><span>Table</span>
          <button type="button" className="rich-toolbar-text-button" onMouseDown={event => event.preventDefault()} onClick={addTableRow}>Add row</button>
          <button type="button" className="rich-toolbar-text-button" onMouseDown={event => event.preventDefault()} onClick={addTableColumn}>Add column</button>
          <button type="button" className="rich-toolbar-text-button" onMouseDown={event => event.preventDefault()} onClick={deleteTableRow}>Delete row</button>
          <button type="button" className="rich-toolbar-text-button" onMouseDown={event => event.preventDefault()} onClick={deleteTableColumn}>Delete column</button>
        </div>
      </div>}
    </div>}
    <div ref={editorRef} contentEditable={!readOnly} suppressContentEditableWarning onInput={event => emit(cleanHtml(event.currentTarget.innerHTML))} onKeyUp={refreshState} onMouseUp={refreshState} className="rich-editor-surface" role="textbox" aria-multiline="true" aria-label="Document body" aria-readonly={readOnly || undefined} data-placeholder="Start writing..." />
    {!readOnly && !hideToolbar && <div className="rich-editor-statusbar"><span>{wordCount.words} {wordCount.words === 1 ? 'word' : 'words'}</span><span>{wordCount.characters} characters</span></div>}
  </div>
}

function DocumentEditorSurface({ value, onChange, readOnly = false }) {
  return <div className="document-page-wrap"><div className="document-ruler" aria-hidden="true"><span>0</span><span>2</span><span>4</span><span>6</span><span>8</span><span>10</span><span>12</span><span>14</span><span>16</span><span>18</span></div><RichEditor value={value} onChange={onChange} readOnly={readOnly} /></div>
}

// Cell styles are stored as free-form JSON and handed straight to React's style
// prop, so only properties we know are safe to render are let through.
const CELL_STYLE_KEYS = ['fontWeight', 'fontStyle', 'textDecoration', 'color', 'backgroundColor', 'textAlign']

function cellStyle(stored) {
  if (!stored || typeof stored !== 'object') return undefined
  const style = {}
  // Sheets saved before styles were keyed by CSS property used {bold: true}.
  if (stored.bold === true) style.fontWeight = 'bold'
  CELL_STYLE_KEYS.forEach(key => { if (typeof stored[key] === 'string') style[key] = stored[key] })
  return Object.keys(style).length ? style : undefined
}

function SpreadsheetEditor({ value, onChange, readOnly = false, workspaceId, documentId, onImport }) {
  const sheets = value?.sheets?.length ? value.sheets : [{ name: 'Sheet 1', rows: [['', '', ''], ['', '', ''], ['', '', '']] }]
  const [activeSheet, setActiveSheet] = useState(0)
  const [selectedCell, setSelectedCell] = useState({ row: 0, column: 0 })
  const [renaming, setRenaming] = useState(false)
  const cellRefs = useRef(new Map())
  const sheetIndex = Math.min(activeSheet, sheets.length - 1)
  const sheet = sheets[sheetIndex]
  const columnCount = sheet.rows.reduce((widest, row) => Math.max(widest, row.length), 0)
  // One pass over the sheet per change rather than one evaluation per cell per
  // render, which is what the old per-cell helper cost.
  const evaluated = useMemo(() => evaluateSheet(sheet.rows), [sheet.rows])
  const selectedRaw = sheet.rows[selectedCell.row]?.[selectedCell.column] ?? ''

  const patchSheet = patch => onChange({ ...value, sheets: sheets.map((item, index) => index === sheetIndex ? { ...item, ...(typeof patch === 'function' ? patch(item) : patch) } : item) })
  const updateCell = (rowIndex, columnIndex, cellValue) => patchSheet(item => ({ rows: item.rows.map((row, r) => r === rowIndex ? row.map((cell, c) => c === columnIndex ? cellValue : cell) : row) }))
  const addRow = () => patchSheet(item => ({ rows: [...item.rows, Array(columnCount || 3).fill('')] }))
  const addColumn = () => patchSheet(item => ({ rows: item.rows.map(row => [...row, '']) }))
  const deleteRow = () => {
    if (sheet.rows.length <= 1) return
    patchSheet(item => ({ rows: item.rows.filter((row, index) => index !== selectedCell.row) }))
    setSelectedCell(current => ({ ...current, row: Math.max(0, Math.min(current.row, sheet.rows.length - 2)) }))
  }
  const deleteColumn = () => {
    if (columnCount <= 1) return
    patchSheet(item => ({ rows: item.rows.map(row => row.filter((cell, index) => index !== selectedCell.column)) }))
    setSelectedCell(current => ({ ...current, column: Math.max(0, Math.min(current.column, columnCount - 2)) }))
  }
  const addSheet = () => { const next = [...sheets, { name: `Sheet ${sheets.length + 1}`, rows: [['', '', ''], ['', '', ''], ['', '', '']] }]; onChange({ ...value, sheets: next }); setActiveSheet(next.length - 1); setSelectedCell({ row: 0, column: 0 }) }
  const deleteSheet = () => {
    if (sheets.length <= 1) return
    onChange({ ...value, sheets: sheets.filter((item, index) => index !== sheetIndex) })
    setActiveSheet(Math.max(0, sheetIndex - 1))
    setSelectedCell({ row: 0, column: 0 })
  }
  const renameSheet = name => patchSheet({ name: name.slice(0, 60) || 'Sheet' })
  const toggleCellStyle = (property, on, off = '') => {
    const key = `${selectedCell.row}:${selectedCell.column}`
    patchSheet(item => {
      const current = cellStyle(item.cell_styles?.[key]) || {}
      return { cell_styles: { ...(item.cell_styles || {}), [key]: { ...current, [property]: current[property] === on ? off : on } } }
    })
  }
  const setCellStyle = (property, styleValue) => {
    const key = `${selectedCell.row}:${selectedCell.column}`
    patchSheet(item => ({ cell_styles: { ...(item.cell_styles || {}), [key]: { ...(cellStyle(item.cell_styles?.[key]) || {}), [property]: styleValue } } }))
  }

  const focusCell = (row, column) => {
    if (row < 0 || column < 0 || row >= sheet.rows.length || column >= columnCount) return
    setSelectedCell({ row, column })
    const input = cellRefs.current.get(`${row}:${column}`)
    if (input) { input.focus(); input.select() }
  }
  // Arrow keys move between cells the way a spreadsheet does. Left and right
  // only move when the caret is already at the edge of the text, so they still
  // work for editing the cell you are in.
  const handleKeyDown = (event, row, column) => {
    const input = event.currentTarget
    const atStart = input.selectionStart === 0 && input.selectionEnd === 0
    const atEnd = input.selectionStart === input.value.length && input.selectionEnd === input.value.length
    if (event.key === 'ArrowUp') { event.preventDefault(); focusCell(row - 1, column) }
    else if (event.key === 'ArrowDown' || event.key === 'Enter') { event.preventDefault(); focusCell(row + 1, column) }
    else if (event.key === 'ArrowLeft' && atStart) { event.preventDefault(); focusCell(row, column - 1) }
    else if (event.key === 'ArrowRight' && atEnd) { event.preventDefault(); focusCell(row, column + 1) }
  }

  const exportCsv = () => { const csv = evaluated.map(row => row.map(cell => `"${String(cell || '').replaceAll('"', '""')}"`).join(',')).join('\n'); const url = URL.createObjectURL(new Blob([csv], { type: 'text/csv' })); const link = document.createElement('a'); link.href = url; link.download = `${sheet.name}.csv`; link.click(); URL.revokeObjectURL(url) }
  const exportXlsx = async () => { const response = await fetch(`/api/workspaces/${workspaceId}/documents/${documentId}/export/`, { credentials: 'include', headers: headers(workspaceId) }); if (!response.ok) throw new Error('Spreadsheet export failed.'); const url = URL.createObjectURL(await response.blob()); const link = document.createElement('a'); link.href = url; link.download = 'spreadsheet.xlsx'; link.click(); URL.revokeObjectURL(url) }
  const importFile = async event => { const file = event.target.files?.[0]; event.target.value = ''; if (!file || !workspaceId) return; const form = new FormData(); form.append('file', file); const response = await fetch(`/api/workspaces/${workspaceId}/spreadsheets/import/`, { method: 'POST', credentials: 'include', headers: await csrf(headers(workspaceId)), body: form }); const data = await readJsonResponse(response, 'Spreadsheet import failed.'); if (!response.ok) throw new Error(data.error || 'Spreadsheet import failed.'); onImport(data) }

  return <div className="spreadsheet-editor">
    <div className="spreadsheet-tabs">
      {sheets.map((item, index) => <button type="button" className={index === sheetIndex ? 'active' : ''} onClick={() => { setActiveSheet(index); setSelectedCell({ row: 0, column: 0 }) }} key={item.name + index}>{item.name}</button>)}
      {!readOnly && <button type="button" className="spreadsheet-tab-add" onClick={addSheet} aria-label="Add sheet" title="Add sheet"><Plus size={13} /></button>}
    </div>
    <div className="spreadsheet-formula-bar">
      <span className="spreadsheet-cell-name">{columnLabel(selectedCell.column)}{selectedCell.row + 1}</span>
      <input
        className="spreadsheet-formula-input"
        value={selectedRaw}
        onChange={event => updateCell(selectedCell.row, selectedCell.column, event.target.value)}
        placeholder="Value, or a formula such as =SUM(A1:A3)"
        readOnly={readOnly}
        aria-label="Formula bar"
      />
    </div>
    <div className="spreadsheet-toolbar">
      {renaming && !readOnly
        ? <input className="spreadsheet-name-input" value={sheet.name} autoFocus onChange={event => renameSheet(event.target.value)} onBlur={() => setRenaming(false)} onKeyDown={event => { if (event.key === 'Enter' || event.key === 'Escape') setRenaming(false) }} aria-label="Sheet name" />
        : <button type="button" className="spreadsheet-name-button" onClick={() => setRenaming(true)} disabled={readOnly} title="Rename sheet">{sheet.name}</button>}
      <button type="button" className="secondary-button" onClick={addRow} disabled={readOnly}>Add row</button>
      <button type="button" className="secondary-button" onClick={addColumn} disabled={readOnly}>Add column</button>
      <button type="button" className="secondary-button" onClick={deleteRow} disabled={readOnly || sheet.rows.length <= 1}>Delete row {selectedCell.row + 1}</button>
      <button type="button" className="secondary-button" onClick={deleteColumn} disabled={readOnly || columnCount <= 1}>Delete column {columnLabel(selectedCell.column)}</button>
      <button type="button" className="secondary-button" onClick={() => toggleCellStyle('fontWeight', 'bold', 'normal')} disabled={readOnly} title="Bold selected cell"><Bold size={14} /></button>
      <button type="button" className="secondary-button" onClick={() => toggleCellStyle('fontStyle', 'italic', 'normal')} disabled={readOnly} title="Italic selected cell"><Italic size={14} /></button>
      {['left', 'center', 'right'].map(align => <button type="button" className="secondary-button" key={align} onClick={() => setCellStyle('textAlign', align)} disabled={readOnly} title={`Align ${align}`}>{align === 'left' ? <AlignLeft size={14} /> : align === 'center' ? <AlignCenter size={14} /> : <AlignRight size={14} />}</button>)}
      <label className="rich-color-control" title="Cell text color"><input type="color" defaultValue="#172033" onChange={event => setCellStyle('color', event.target.value)} disabled={readOnly} /><span>A</span></label>
      <button type="button" className="secondary-button" onClick={deleteSheet} disabled={readOnly || sheets.length <= 1}>Delete sheet</button>
      <button type="button" className="secondary-button" onClick={exportCsv}>Export CSV</button>
      <button type="button" className="secondary-button" onClick={() => exportXlsx().catch(error => console.error('Spreadsheet export failed', error))}>Export XLSX</button>
      <label className="secondary-button">Import CSV/XLSX<input type="file" accept=".csv,.xlsx" hidden onChange={event => importFile(event).catch(error => console.error('Spreadsheet import failed', error))} /></label>
    </div>
    <div className="spreadsheet-scroll">
      <table>
        <thead>
          <tr>
            <th className="spreadsheet-corner" aria-label="Sheet" />
            {Array.from({ length: columnCount }, (unused, index) => <th key={index} className={index === selectedCell.column ? 'active' : ''} scope="col">{columnLabel(index)}</th>)}
          </tr>
        </thead>
        <tbody>
          {sheet.rows.map((row, rowIndex) => <tr key={rowIndex}>
            <th className={rowIndex === selectedCell.row ? 'active' : ''} scope="row">{rowIndex + 1}</th>
            {Array.from({ length: columnCount }, (unused, columnIndex) => {
              const raw = row[columnIndex] ?? ''
              const isFormula = typeof raw === 'string' && raw.startsWith('=')
              const selected = rowIndex === selectedCell.row && columnIndex === selectedCell.column
              return <td key={columnIndex} className={selected ? 'selected' : ''} style={cellStyle(sheet.cell_styles?.[`${rowIndex}:${columnIndex}`])}>
                <input
                  ref={node => { if (node) cellRefs.current.set(`${rowIndex}:${columnIndex}`, node); else cellRefs.current.delete(`${rowIndex}:${columnIndex}`) }}
                  value={raw}
                  onFocus={() => setSelectedCell({ row: rowIndex, column: columnIndex })}
                  onChange={event => updateCell(rowIndex, columnIndex, event.target.value)}
                  onKeyDown={event => handleKeyDown(event, rowIndex, columnIndex)}
                  readOnly={readOnly}
                  aria-label={`${columnLabel(columnIndex)}${rowIndex + 1}`}
                />
                {isFormula && <small className={FORMULA_ERRORS.includes(evaluated[rowIndex]?.[columnIndex]) ? 'spreadsheet-formula-result is-error' : 'spreadsheet-formula-result'}>{evaluated[rowIndex]?.[columnIndex]}</small>}
              </td>
            })}
          </tr>)}
        </tbody>
      </table>
    </div>
  </div>
}

function FileDeleteDialog({ target, onCancel, onConfirm }) {
  if (!target) return null
  const name = target.type === 'file' ? target.item.original_name : target.item.title
  return <div className="modal-backdrop" onMouseDown={onCancel}><form className="modal file-delete-dialog" role="dialog" aria-modal="true" aria-labelledby="file-delete-title" onSubmit={event => { event.preventDefault(); onConfirm() }} onMouseDown={event => event.stopPropagation()}><div className="modal-heading"><div><p className="eyebrow">Files</p><h2 id="file-delete-title">Delete this item?</h2></div><button type="button" className="close-button" onClick={onCancel} aria-label="Close delete dialog"><X size={18} /></button></div><p className="file-delete-copy"><strong>{name}</strong> will be removed from the workspace. This action cannot be undone.</p><div className="file-delete-actions"><button type="button" className="secondary-button" onClick={onCancel}>Cancel</button><button type="submit" className="file-delete-confirm">Delete</button></div></form></div>
}

function FileRestoreDialog({ target, onCancel, onConfirm }) {
  if (!target) return null
  return <div className="modal-backdrop" onMouseDown={onCancel}><form className="modal file-delete-dialog" role="dialog" aria-modal="true" aria-labelledby="file-restore-title" onSubmit={event => { event.preventDefault(); onConfirm() }} onMouseDown={event => event.stopPropagation()}><div className="modal-heading"><div><p className="eyebrow">Files</p><h2 id="file-restore-title">Restore this version?</h2></div><button type="button" className="close-button" onClick={onCancel} aria-label="Close restore dialog"><X size={18} /></button></div><p className="file-delete-copy">The version from {formatDateTime(target.created_at)} will become the current document. The current version remains in history.</p><div className="file-delete-actions"><button type="button" className="secondary-button" onClick={onCancel}>Cancel</button><button type="submit" className="primary-button">Restore</button></div></form></div>
}

function PresentationToolbar({ readOnly, selectedBlock, onAddTextBox, onAddColorBox, onAddImage, onUploadImage, onAddIcon, onAddTitle, onResizeSlide, onBringForward, onSendBackward, onDeleteBlock }) {
  const format = command => { document.execCommand(command, false, null) }
  const button = (label, command) => <button type="button" className="presentation-tool-button" onMouseDown={event => event.preventDefault()} onClick={() => format(command)} disabled={readOnly}>{label}</button>
  // Ordering and deletion act on whichever element was last clicked, so they
  // stay disabled until there is something for them to act on.
  const hasSelection = Boolean(selectedBlock)
  return <div className="presentation-toolbar" role="toolbar" aria-label="Presentation tools">
    <span className="presentation-toolbar-label">Slide tools</span>
    <button type="button" className="presentation-tool-button presentation-add-text" onClick={onAddTextBox} disabled={readOnly}>Add text box</button>
    <button type="button" className="presentation-tool-button" onClick={onAddTitle} disabled={readOnly}>Add title</button>
    <button type="button" className="presentation-tool-button" onClick={onAddColorBox} disabled={readOnly}>Color box</button>
    <label className={`presentation-tool-button ${readOnly ? 'is-disabled' : ''}`} title="Upload an image from this computer">Upload image<input type="file" accept="image/*" hidden disabled={readOnly} onChange={onUploadImage} /></label>
    <button type="button" className="presentation-tool-button" onClick={onAddImage} disabled={readOnly}>Image by link</button>
    <button type="button" className="presentation-tool-button" onClick={onAddIcon} disabled={readOnly}>Add icon</button>
    <button type="button" className="presentation-tool-button" onClick={onResizeSlide} disabled={readOnly}>Resize slide</button>
    {button('Bold', 'bold')}{button('Italic', 'italic')}{button('Underline', 'underline')}{button('Bullets', 'insertUnorderedList')}
    {button('Align left', 'justifyLeft')}{button('Center', 'justifyCenter')}{button('Align right', 'justifyRight')}
    <button type="button" className="presentation-tool-button" onClick={onBringForward} disabled={readOnly || !hasSelection} title="Bring the selected element in front of the others">Bring forward</button>
    <button type="button" className="presentation-tool-button" onClick={onSendBackward} disabled={readOnly || !hasSelection} title="Send the selected element behind the others">Send back</button>
    <button type="button" className="presentation-tool-button" onClick={onDeleteBlock} disabled={readOnly || !hasSelection} title="Delete the selected element">Delete element</button>
  </div>
}

function promptForImage(label) {
  const entered = window.prompt(label)
  if (entered === null) return ''
  const url = safeUrl(entered)
  if (!url) toast.error('Image links must start with http://, https://, or / .')
  return url
}

// Keys are the block-address prefix; "title" and "body" are deliberately absent
// because those two live in slide.layout rather than in a collection.
const SLIDE_COLLECTIONS = { text: 'text_boxes', color: 'color_boxes', image: 'images', icon: 'icons' }

// Base stacking order when an element has never been reordered, so freshly
// added elements land above the built-in title and body rather than behind them.
const BASE_LAYER = { title: 2, body: 1, color: 3, image: 4, icon: 5, text: 6 }

function PresentationSlideEditor({ slide, onChange, readOnly = false, workspaceId, onStatus }) {
  const canvasRef = useRef(null)
  const dragState = useRef(null)
  const [selectedBlock, setSelectedBlock] = useState(null)
  const layout = {
    title: { x: 7, y: 7, width: 86, height: 18 },
    body: { x: 7, y: 29, width: 86, height: 62 },
    ...(slide.layout || {}),
  }
  const textBoxes = slide.text_boxes || []
  const colorBoxes = slide.color_boxes || []
  const images = slide.images || []
  const icons = slide.icons || []
  // Every placed element is addressed as "<prefix>-<index>" so one set of drag,
  // resize, and delete handlers covers text boxes, color boxes, images, and
  // icons alike. The built-in title and body live in slide.layout instead.
  const collectionOf = block => SLIDE_COLLECTIONS[block.split('-')[0]]
  const blockLayoutFor = block => {
    const collection = collectionOf(block)
    return collection ? (slide[collection] || [])[Number(block.split('-')[1])] : layout[block]
  }
  const updateLayout = (block, values) => {
    const collection = collectionOf(block)
    if (collection) {
      const index = Number(block.split('-')[1])
      onChange({ ...slide, [collection]: (slide[collection] || []).map((item, itemIndex) => itemIndex === index ? { ...item, ...values } : item) })
      return
    }
    onChange({ ...slide, layout: { ...layout, [block]: { ...layout[block], ...values } } })
  }
  const removeBlock = block => {
    const collection = collectionOf(block)
    if (!collection) return
    const index = Number(block.split('-')[1])
    onChange({ ...slide, [collection]: (slide[collection] || []).filter((item, itemIndex) => itemIndex !== index) })
    setSelectedBlock(null)
  }

  const layerOf = (block, item) => Number.isFinite(item?.z) ? item.z : BASE_LAYER[block.split('-')[0]] || 1
  const allLayers = () => [
    layerOf('title', layout.title), layerOf('body', layout.body),
    ...textBoxes.map(item => layerOf('text', item)), ...colorBoxes.map(item => layerOf('color', item)),
    ...images.map(item => layerOf('image', item)), ...icons.map(item => layerOf('icon', item)),
  ]
  const restack = direction => {
    if (!selectedBlock) return
    const layers = allLayers()
    updateLayout(selectedBlock, { z: direction > 0 ? Math.max(...layers) + 1 : Math.min(...layers) - 1 })
  }

  const startDrag = (event, block) => {
    event.preventDefault()
    event.currentTarget.setPointerCapture(event.pointerId)
    setSelectedBlock(block)
    const blockLayout = blockLayoutFor(block)
    dragState.current = { block, startX: event.clientX, startY: event.clientY, x: blockLayout.x, y: blockLayout.y }
  }
  const moveDrag = event => {
    const drag = dragState.current
    const canvas = canvasRef.current
    if (!drag || !canvas) return
    const bounds = canvas.getBoundingClientRect()
    const blockLayout = blockLayoutFor(drag.block)
    const x = Math.max(0, Math.min(100 - blockLayout.width, drag.x + ((event.clientX - drag.startX) / bounds.width) * 100))
    const y = Math.max(0, Math.min(100 - blockLayout.height, drag.y + ((event.clientY - drag.startY) / bounds.height) * 100))
    updateLayout(drag.block, { x, y })
  }
  const finishDrag = () => { dragState.current = null }
  const captureSize = (event, block) => {
    if (dragState.current || !canvasRef.current) return
    const bounds = canvasRef.current.getBoundingClientRect()
    const elementBounds = event.currentTarget.getBoundingClientRect()
    const blockLayout = blockLayoutFor(block)
    updateLayout(block, { width: Math.min(100 - blockLayout.x, (elementBounds.width / bounds.width) * 100), height: Math.min(100 - blockLayout.y, (elementBounds.height / bounds.height) * 100) })
  }

  // Arrow keys nudge the selected element. Typing inside a text box must not
  // move it, so anything originating in a field or editable surface is ignored -
  // which still leaves the drag handle, a plain button, as the way to select an
  // element and then position it from the keyboard.
  const handleCanvasKeyDown = event => {
    if (readOnly || !selectedBlock) return
    const target = event.target
    if (target.tagName === 'INPUT' || target.tagName === 'TEXTAREA' || target.isContentEditable) return
    if (event.key === 'Delete' || event.key === 'Backspace') { event.preventDefault(); removeBlock(selectedBlock); return }
    const step = event.shiftKey ? 0.25 : 1
    const moves = { ArrowUp: [0, -step], ArrowDown: [0, step], ArrowLeft: [-step, 0], ArrowRight: [step, 0] }
    const move = moves[event.key]
    if (!move) return
    event.preventDefault()
    const blockLayout = blockLayoutFor(selectedBlock)
    if (!blockLayout) return
    updateLayout(selectedBlock, {
      x: Math.max(0, Math.min(100 - blockLayout.width, blockLayout.x + move[0])),
      y: Math.max(0, Math.min(100 - blockLayout.height, blockLayout.y + move[1])),
    })
  }

  const blockStyle = block => ({ left: `${layout[block].x}%`, top: `${layout[block].y}%`, width: `${layout[block].width}%`, height: `${layout[block].height}%`, zIndex: layerOf(block, layout[block]) })
  const placedStyle = (block, item, extra = {}) => ({ left: `${item.x}%`, top: `${item.y}%`, width: `${item.width}%`, height: `${item.height}%`, zIndex: layerOf(block, item), ...extra })
  const blockClass = (block, base) => `${base}${selectedBlock === block ? ' is-selected' : ''}`
  const dragHandle = (block, label) => <button type="button" className="slide-drag-handle" onPointerDown={event => startDrag(event, block)} onPointerMove={moveDrag} onPointerUp={finishDrag} disabled={readOnly}>{label}</button>
  const blockControls = (block, label) => readOnly ? null : <>{dragHandle(block, label)}<button type="button" className="slide-delete-handle" onClick={() => removeBlock(block)} aria-label={`Delete ${label.replace('Drag ', '')}`} title="Delete"><X size={12} /></button></>

  const addTextBox = () => onChange({ ...slide, text_boxes: [...textBoxes, { id: `text-${Date.now()}`, text: 'New text box', x: 12, y: 18 + (textBoxes.length * 8) % 60, width: 34, height: 16 }] })
  const addTitle = () => onChange({ ...slide, text_boxes: [...textBoxes, { id: `title-${Date.now()}`, text: 'New title', x: 12, y: 8, width: 60, height: 14 }] })
  const addColorBox = () => onChange({ ...slide, color_boxes: [...colorBoxes, { id: `color-${Date.now()}`, x: 50, y: 20 + (colorBoxes.length * 8) % 60, width: 22, height: 18, color: '#dbeafe' }] })
  const addImageFromUrl = url => onChange({ ...slide, images: [...images, { id: `image-${Date.now()}`, url, x: 42, y: 20, width: 28, height: 28 }] })
  const addImage = () => { const url = promptForImage('Image URL'); if (url) addImageFromUrl(url) }
  const addIcon = () => { const url = promptForImage('Icon image URL'); if (url) onChange({ ...slide, icons: [...icons, { id: `icon-${Date.now()}`, url, x: 75, y: 10, width: 10, height: 10 }] }) }
  // Slides used to accept images only as a pasted link. Uploads go through the
  // workspace file store the rest of the app already uses, so the picture is
  // kept with the workspace instead of depending on somebody else's server.
  const uploadImage = async event => {
    const file = event.target.files?.[0]
    event.target.value = ''
    if (!file || !workspaceId) return
    onStatus?.('Uploading image…')
    const form = new FormData()
    form.append('file', file)
    const response = await fetch(`/api/workspaces/${workspaceId}/files/`, { method: 'POST', credentials: 'include', headers: await csrf(headers(workspaceId)), body: form })
    const data = await readJsonResponse(response, 'The image could not be uploaded.')
    if (!response.ok || !data.file?.url) throw new Error(data.error || 'The image could not be uploaded.')
    addImageFromUrl(data.file.url)
    onStatus?.('Image added to the slide.')
  }
  const resizeSlide = () => onChange({ ...slide, aspect_ratio: slide.aspect_ratio === '4/3' ? '16/9' : '4/3' })

  return <div className="presentation-slide-shell">
    <PresentationToolbar
      readOnly={readOnly}
      selectedBlock={selectedBlock}
      onAddTextBox={addTextBox}
      onAddTitle={addTitle}
      onAddColorBox={addColorBox}
      onAddImage={addImage}
      onUploadImage={event => uploadImage(event).catch(error => onStatus?.(error.message || 'The image could not be uploaded.'))}
      onAddIcon={addIcon}
      onResizeSlide={resizeSlide}
      onBringForward={() => restack(1)}
      onSendBackward={() => restack(-1)}
      onDeleteBlock={() => selectedBlock && removeBlock(selectedBlock)}
    />
    <div className="presentation-slide" style={{ aspectRatio: slide.aspect_ratio || '16/9' }} ref={canvasRef} onKeyDown={handleCanvasKeyDown}>
      <section className={blockClass('title', 'slide-editable-block slide-title-block')} style={blockStyle('title')} onPointerDown={() => setSelectedBlock('title')} onPointerUp={event => captureSize(event, 'title')}>
        {!readOnly && dragHandle('title', 'Drag title')}
        <input value={slide.title || ''} onChange={event => onChange({ ...slide, title: event.target.value })} placeholder="Slide title" readOnly={readOnly} />
      </section>
      <section className={blockClass('body', 'slide-editable-block slide-body-block')} style={blockStyle('body')} onPointerDown={() => setSelectedBlock('body')} onPointerUp={event => captureSize(event, 'body')}>
        {!readOnly && dragHandle('body', 'Drag text')}
        <RichEditor value={slide.body || ''} onChange={body => onChange({ ...slide, body })} compact hideToolbar readOnly={readOnly} />
      </section>
      {textBoxes.map((box, index) => <section key={box.id || index} className={blockClass(`text-${index}`, 'slide-editable-block slide-text-box')} style={placedStyle(`text-${index}`, box)} onPointerDown={() => setSelectedBlock(`text-${index}`)} onPointerUp={event => captureSize(event, `text-${index}`)}>{blockControls(`text-${index}`, 'Drag text')}<RichEditor value={box.text || ''} onChange={text => onChange({ ...slide, text_boxes: textBoxes.map((item, itemIndex) => itemIndex === index ? { ...item, text } : item) })} compact hideToolbar readOnly={readOnly} /></section>)}
      {colorBoxes.map((box, index) => <section key={box.id || index} className={blockClass(`color-${index}`, 'slide-editable-block slide-color-box')} style={placedStyle(`color-${index}`, box, { background: box.color })} onPointerDown={() => setSelectedBlock(`color-${index}`)} onPointerUp={event => captureSize(event, `color-${index}`)}>{blockControls(`color-${index}`, 'Drag box')}{!readOnly && <input type="color" className="slide-color-input" value={box.color || '#dbeafe'} onChange={event => updateLayout(`color-${index}`, { color: event.target.value })} aria-label="Box color" />}</section>)}
      {images.map((image, index) => <section key={image.id || index} className={blockClass(`image-${index}`, 'slide-editable-block slide-image-box')} style={placedStyle(`image-${index}`, image)} onPointerDown={() => setSelectedBlock(`image-${index}`)} onPointerUp={event => captureSize(event, `image-${index}`)}>{blockControls(`image-${index}`, 'Drag image')}<img src={image.url} alt={image.alt || ''} /></section>)}
      {icons.map((icon, index) => <section key={icon.id || index} className={blockClass(`icon-${index}`, 'slide-editable-block slide-icon-box')} style={placedStyle(`icon-${index}`, icon)} onPointerDown={() => setSelectedBlock(`icon-${index}`)} onPointerUp={event => captureSize(event, `icon-${index}`)}>{blockControls(`icon-${index}`, 'Drag icon')}<img src={icon.url} alt="" /></section>)}
    </div>
  </div>
}

// Full-screen playback. The editor chrome - handles, colour pickers, toolbars -
// is all absent here, so what a reader sees is only the slide itself.
function PresentationPlayer({ slides, startIndex = 0, onClose }) {
  const [index, setIndex] = useState(startIndex)
  const shellRef = useRef(null)
  const slide = slides[Math.min(index, slides.length - 1)] || { title: '', body: '' }
  const layout = { title: { x: 7, y: 7, width: 86, height: 18 }, body: { x: 7, y: 29, width: 86, height: 62 }, ...(slide.layout || {}) }
  const layerOf = (prefix, item) => Number.isFinite(item?.z) ? item.z : BASE_LAYER[prefix] || 1
  const placed = (prefix, item, extra = {}) => ({ left: `${item.x}%`, top: `${item.y}%`, width: `${item.width}%`, height: `${item.height}%`, zIndex: layerOf(prefix, item), ...extra })

  useEffect(() => { shellRef.current?.focus() }, [])
  useEffect(() => {
    const onKey = event => {
      if (event.key === 'Escape') onClose()
      else if (['ArrowRight', 'ArrowDown', ' ', 'PageDown'].includes(event.key)) { event.preventDefault(); setIndex(current => Math.min(slides.length - 1, current + 1)) }
      else if (['ArrowLeft', 'ArrowUp', 'PageUp'].includes(event.key)) { event.preventDefault(); setIndex(current => Math.max(0, current - 1)) }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [slides.length, onClose])

  return <div className="presentation-player" role="dialog" aria-modal="true" aria-label="Presentation" ref={shellRef} tabIndex={-1}>
    <div className="presentation-player-stage" style={{ aspectRatio: slide.aspect_ratio || '16/9' }}>
      <section className="player-block" style={placed('title', layout.title)}><h2>{slide.title || ''}</h2></section>
      <section className="player-block" style={placed('body', layout.body)}><div dangerouslySetInnerHTML={{ __html: cleanHtml(slide.body || '') }} /></section>
      {(slide.color_boxes || []).map((box, i) => <section key={box.id || i} className="player-block" style={placed('color', box, { background: box.color })} />)}
      {(slide.text_boxes || []).map((box, i) => <section key={box.id || i} className="player-block" style={placed('text', box)}><div dangerouslySetInnerHTML={{ __html: cleanHtml(box.text || '') }} /></section>)}
      {(slide.images || []).map((image, i) => <section key={image.id || i} className="player-block" style={placed('image', image)}><img src={image.url} alt={image.alt || ''} /></section>)}
      {(slide.icons || []).map((icon, i) => <section key={icon.id || i} className="player-block" style={placed('icon', icon)}><img src={icon.url} alt="" /></section>)}
    </div>
    <div className="presentation-player-bar">
      <button type="button" onClick={() => setIndex(current => Math.max(0, current - 1))} disabled={index === 0}>Previous</button>
      <span>{Math.min(index, slides.length - 1) + 1} / {slides.length}</span>
      <button type="button" onClick={() => setIndex(current => Math.min(slides.length - 1, current + 1))} disabled={index >= slides.length - 1}>Next</button>
      <button type="button" className="presentation-player-close" onClick={onClose}>Exit</button>
    </div>
  </div>
}

export function FilesWorkspaceView({ workspaceId, currentUserId, notificationDocumentId = null, onNotificationDocumentHandled, onExit = null, exitLabel = '' }) {
  const [documents, setDocuments] = useState([])
  // The uploaded file currently open in the in-app viewer, if any.
  const [preview, setPreview] = useState(null)
  const [files, setFiles] = useState([])
  const [members, setMembers] = useState([])
  const [resourcesLoaded, setResourcesLoaded] = useState(false)
  const [selected, setSelected] = useState(null)
  const [documentHtml, setDocumentHtml] = useState('')
  const [slides, setSlides] = useState([])
  const [spreadsheetData, setSpreadsheetData] = useState({ sheets: [] })
  const [activeSlide, setActiveSlide] = useState(0)
  const [viewMode, setViewMode] = useState(() => localStorage.getItem('workspace-files-view') || 'grid')
  const [category, setCategory] = useState('all')
  const [query, setQuery] = useState('')
  const [sort, setSort] = useState('newest')
  const [status, setStatus] = useState('')
  const [dirty, setDirty] = useState(false)
  const [failedSave, setFailedSave] = useState(null)
  const [busy, setBusy] = useState(false)
  const [commentsOpen, setCommentsOpen] = useState(false)
  const [shareOpen, setShareOpen] = useState(false)
  const [comments, setComments] = useState([])
  const [shares, setShares] = useState([])
  const [commentDraft, setCommentDraft] = useState('')
  const [dragActive, setDragActive] = useState(false)
  const [conflict, setConflict] = useState(null)
  const [historyOpen, setHistoryOpen] = useState(false)
  const [presenting, setPresenting] = useState(false)
  const [revisions, setRevisions] = useState([])
  const [shareUserId, setShareUserId] = useState('')
  const [sharePermission, setSharePermission] = useState('comment')
  const [deleteTarget, setDeleteTarget] = useState(null)
  const [restoreTarget, setRestoreTarget] = useState(null)
  const draggedSlideIndex = useRef(null)
  const handledNotificationDocumentRef = useRef(null)
  const documentsRef = useRef([])

  const load = useCallback(async () => {
    const [documentResponse, fileResponse, memberResponse] = await Promise.all([
      fetch(`/api/workspaces/${workspaceId}/documents/`, { credentials: 'include', headers: headers(workspaceId) }),
      fetch(`/api/workspaces/${workspaceId}/files/`, { credentials: 'include', headers: headers(workspaceId) }),
      fetch(`/api/workspaces/${workspaceId}/members/`, { credentials: 'include', headers: headers(workspaceId) }),
    ])
    const [documentData, fileData, memberData] = await Promise.all([
      readJsonResponse(documentResponse, 'Documents could not be loaded.'),
      readJsonResponse(fileResponse, 'Uploads could not be loaded.'),
      readJsonResponse(memberResponse, 'Team members could not be loaded.'),
    ])
    if (!documentResponse.ok) throw new Error(documentData.error || 'Documents could not be loaded.')
    if (!fileResponse.ok) throw new Error(fileData.error || 'Uploads could not be loaded.')
    if (!memberResponse.ok) throw new Error(memberData.error || 'Team members could not be loaded.')
    setDocuments(documentData.documents || [])
    setFiles(fileData.files || [])
    setMembers(memberData.members || [])
    setResourcesLoaded(true)
  }, [workspaceId])

  useEffect(() => { load().catch(() => setStatus('Could not load workspace files.')) }, [load])
  useEffect(() => { documentsRef.current = documents }, [documents])
  useEffect(() => { localStorage.setItem('workspace-files-view', viewMode) }, [viewMode])

  const openDocument = async document => {
    setSelected(document)
    setDocumentHtml(document.content?.html || document.content?.text || '')
    setSlides(document.content?.slides?.length ? document.content.slides : [{ title: 'New slide', body: '' }])
    setSpreadsheetData(document.content || { sheets: [] })
    setActiveSlide(0)
    setDirty(false)
    setFailedSave(null)
    setStatus('Saved')
    setCommentsOpen(false)
    setShareOpen(false)
    try {
      const [commentResponse, shareResponse] = await Promise.all([
        fetch(`/api/workspaces/${workspaceId}/documents/${document.id}/comments/`, { credentials: 'include', headers: headers(workspaceId) }),
        fetch(`/api/workspaces/${workspaceId}/documents/${document.id}/shares/`, { credentials: 'include', headers: headers(workspaceId) }),
      ])
      const commentData = await readJsonResponse(commentResponse, 'Comments could not be loaded.')
      const shareData = await readJsonResponse(shareResponse, 'Sharing details could not be loaded.')
      if (!commentResponse.ok) throw new Error(commentData.error || 'Comments could not be loaded.')
      if (!shareResponse.ok) throw new Error(shareData.error || 'Sharing details could not be loaded.')
      setComments(commentData.comments || [])
      setShares(shareData.shares || [])
    } catch (error) { setStatus(error.message || 'Document opened, but collaboration details could not be loaded.') }
  }

  // A document notification names both Files and the exact document. Wait for
  // the browser load to finish, then open that record once instead of dropping
  // the reader on an undifferentiated file list.
  useEffect(() => {
    const targetId = String(notificationDocumentId || '')
    if (!targetId) {
      handledNotificationDocumentRef.current = null
      return undefined
    }
    if (!resourcesLoaded || handledNotificationDocumentRef.current === targetId) return undefined
    handledNotificationDocumentRef.current = targetId
    let cancelled = false
    const openNotificationDocument = async () => {
      try {
        let target = documentsRef.current.find(document => String(document.id) === targetId)
        if (!target) {
          const response = await fetch(`/api/workspaces/${workspaceId}/documents/${targetId}/`, { credentials: 'include', headers: headers(workspaceId) })
          const data = await readJsonResponse(response, 'The document could not be loaded.')
          if (!response.ok) throw new Error(data.error || 'The document could not be loaded.')
          target = data.document
          if (!cancelled) {
            setDocuments(current => current.some(document => String(document.id) === targetId)
              ? current.map(document => String(document.id) === targetId ? target : document)
              : [target, ...current])
          }
        }
        if (!cancelled) await openDocument(target)
      } catch (error) {
        if (!cancelled) setStatus(error.message || 'The document could not be opened.')
      } finally {
        if (!cancelled) onNotificationDocumentHandled?.()
      }
    }
    openNotificationDocument()
    return () => { cancelled = true }
  }, [notificationDocumentId, resourcesLoaded, workspaceId])

  const draftContent = useMemo(() => selected ? (selected.kind === 'presentation' ? { ...selected.content, slides } : selected.kind === 'spreadsheet' ? { ...selected.content, sheets: spreadsheetData.sheets } : { ...selected.content, html: cleanHtml(documentHtml), text: cleanHtml(documentHtml).replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ').trim() }) : null, [selected, slides, spreadsheetData, documentHtml])

  // Identifies exactly what a save would send. Autosave keys its retry off this
  // so a failed attempt does not immediately schedule the same attempt again.
  const saveSignature = useMemo(() => selected && draftContent ? `${selected.id}:${JSON.stringify([selected.title, draftContent])}` : null, [selected, draftContent])

  const saveDocument = useCallback(async () => {
    if (!selected || busy) return
    setBusy(true)
    setStatus('Saving…')
    const content = draftContent
    try {
      const response = await fetch(`/api/workspaces/${workspaceId}/documents/${selected.id}/`, { method: 'PATCH', credentials: 'include', headers: await csrf({ ...headers(workspaceId), 'Content-Type': 'application/json' }), body: JSON.stringify({ title: selected.title, content, base_updated_at: selected.updated_at }) })
      const data = await readJsonResponse(response, 'Changes could not be saved.')
      if (response.status === 409) {
        // Someone else saved first. Keep the local edits on screen and let the
        // author decide, rather than silently overwriting their colleague.
        setConflict(data.document || null)
        setStatus(data.error || 'Someone else saved this document while you were editing.')
        return
      }
      if (!response.ok) throw new Error(data.error || 'Could not save changes.')
      setSelected(data.document)
      setDocuments(current => current.map(item => item.id === data.document.id ? data.document : item))
      setDirty(false)
      setConflict(null)
      setFailedSave(null)
      setStatus('Saved')
    } catch (error) { setStatus(error.message || 'Save failed.'); setFailedSave(saveSignature) } finally { setBusy(false) }
  }, [busy, draftContent, saveSignature, selected, workspaceId])

  // Autosave used to retry without end. A failed save leaves dirty set, which
  // re-ran this effect, and because saveDocument changes identity with busy every
  // attempt scheduled the next one: the endpoint was hit about once a second and
  // the status flipped between saving and failed while the edits never landed.
  // Keying the attempt to the content means a failure waits for the next edit or
  // for the Save button instead of looping.
  useEffect(() => {
    if (!dirty || !selected || conflict || saveSignature === failedSave) return undefined
    setStatus('Unsaved changes')
    const timer = window.setTimeout(saveDocument, 1200)
    return () => window.clearTimeout(timer)
  }, [dirty, saveSignature, selected, conflict, failedSave, saveDocument])

  const createDocument = async kind => {
    setBusy(true)
    try {
      const content = kind === 'presentation' ? { slides: [{ title: 'New slide', body: '' }] } : kind === 'spreadsheet' ? { sheets: [{ name: 'Sheet 1', rows: [['', '', ''], ['', '', ''], ['', '', '']] }] } : { html: '', text: '' }
      const title = kind === 'presentation' ? 'Untitled presentation' : kind === 'spreadsheet' ? 'Untitled spreadsheet' : 'Untitled document'
      const response = await fetch(`/api/workspaces/${workspaceId}/documents/`, { method: 'POST', credentials: 'include', headers: await csrf({ ...headers(workspaceId), 'Content-Type': 'application/json' }), body: JSON.stringify({ title, kind, content }) })
      const data = await readJsonResponse(response, 'The item could not be created.')
      if (!response.ok) throw new Error(data.error || 'Could not create item.')
      setDocuments(current => [data.document, ...current])
      await openDocument(data.document)
    } catch (error) { setStatus(error.message) } finally { setBusy(false) }
  }

  const uploadFiles = async fileList => {
    const chosen = [...(fileList || [])]
    if (!chosen.length) return
    setBusy(true)
    const failures = []
    try {
      for (const [index, file] of chosen.entries()) {
        setStatus(chosen.length > 1 ? `Uploading ${index + 1} of ${chosen.length}...` : 'Uploading...')
        const body = new FormData(); body.append('file', file)
        const response = await fetch(`/api/workspaces/${workspaceId}/files/`, { method: 'POST', credentials: 'include', headers: await csrf(headers(workspaceId)), body })
        const data = await readJsonResponse(response, 'The file could not be uploaded.')
        if (!response.ok) { failures.push(`${file.name}: ${data.error || 'upload failed'}`); continue }
        setFiles(current => [data.file, ...current])
      }
      const uploaded = chosen.length - failures.length
      setStatus(failures.length ? `${uploaded} of ${chosen.length} uploaded. ${failures.join('; ')}` : `${uploaded} file${uploaded === 1 ? '' : 's'} uploaded.`)
    } catch (error) { setStatus(error.message || 'Upload failed.') } finally { setBusy(false) }
  }

  const upload = async event => {
    const chosen = event.target.files
    const list = chosen ? [...chosen] : []
    event.target.value = ''
    await uploadFiles(list)
  }

  const removeFile = async item => {
    setDeleteTarget({ type: 'file', item })
  }

  const openHistory = async () => {
    setHistoryOpen(current => !current)
    if (historyOpen || !selected) return
    const response = await fetch(`/api/workspaces/${workspaceId}/documents/${selected.id}/revisions/`, { credentials: 'include', headers: headers(workspaceId) })
    const data = await readJsonResponse(response, 'Version history could not be loaded.')
    if (!response.ok) return setStatus(data.error || 'Version history could not be loaded.')
    setRevisions(data.revisions || [])
  }

  const restoreRevision = async revision => {
    setRestoreTarget(revision)
  }
  const confirmRestoreRevision = async () => {
    const revision = restoreTarget
    setRestoreTarget(null)
    if (!revision) return
    const response = await fetch(`/api/workspaces/${workspaceId}/documents/${selected.id}/revisions/${revision.id}/restore/`, { method: 'POST', credentials: 'include', headers: await csrf(headers(workspaceId)) })
    const data = await readJsonResponse(response, 'The version could not be restored.')
    if (!response.ok) return setStatus(data.error || 'Could not restore that version.')
    await openDocument(data.document)
    setStatus('Version restored.')
  }

  const discardConflict = async () => {
    if (!conflict) return
    setConflict(null)
    await openDocument(conflict)
    setStatus('Reloaded the newer version.')
  }

  const overwriteConflict = () => {
    // Drop the base stamp so the next save is unconditional.
    setSelected(current => ({ ...current, updated_at: conflict?.updated_at || current.updated_at }))
    setConflict(null)
    setDirty(true)
    setStatus('Your version will overwrite theirs on the next save.')
  }

  const addComment = async event => {
    event.preventDefault()
    if (!commentDraft.trim()) return
    const response = await fetch(`/api/workspaces/${workspaceId}/documents/${selected.id}/comments/`, { method: 'POST', credentials: 'include', headers: await csrf({ ...headers(workspaceId), 'Content-Type': 'application/json' }), body: JSON.stringify({ body: commentDraft.trim(), anchor: selected.kind === 'presentation' ? { slide: activeSlide + 1 } : {} }) })
    const data = await readJsonResponse(response, 'The comment could not be posted.')
    if (!response.ok) return setStatus(data.error || 'Comment could not be posted.')
    setComments(current => [...current, data.comment]); setCommentDraft(''); setStatus('Comment posted.')
  }

  const resolveComment = async comment => {
    const response = await fetch(`/api/workspaces/${workspaceId}/documents/${selected.id}/comments/${comment.id}/`, { method: 'PATCH', credentials: 'include', headers: await csrf({ ...headers(workspaceId), 'Content-Type': 'application/json' }), body: JSON.stringify({ resolved: !comment.resolved }) })
    const data = await readJsonResponse(response, 'The comment could not be updated.')
    if (response.ok) setComments(current => current.map(item => item.id === comment.id ? data.comment : item))
  }

  const shareDocument = async event => {
    event.preventDefault()
    if (!shareUserId) return
    const response = await fetch(`/api/workspaces/${workspaceId}/documents/${selected.id}/shares/`, { method: 'POST', credentials: 'include', headers: await csrf({ ...headers(workspaceId), 'Content-Type': 'application/json' }), body: JSON.stringify({ user_id: Number(shareUserId), permission: sharePermission }) })
    const data = await readJsonResponse(response, 'The document could not be shared.')
    if (!response.ok) return setStatus(data.error || 'Document could not be shared.')
    setShares(current => [...current.filter(item => item.user_id !== data.share.user_id), data.share]); setShareUserId(''); setStatus('Shared with team member.')
  }

  const removeDocument = async () => {
    if (!selected) return
    setDeleteTarget({ type: 'document', item: selected })
  }

  const confirmDelete = async () => {
    const target = deleteTarget
    setDeleteTarget(null)
    if (!target) return
    if (target.type === 'file') return removeFileConfirmed(target.item)
    return removeDocumentConfirmed(target.item)
  }
  const removeFileConfirmed = async item => {
    const response = await fetch(`/api/workspaces/${workspaceId}/files/${item.id}/`, { method: 'DELETE', credentials: 'include', headers: await csrf(headers(workspaceId)) })
    const data = await readJsonResponse(response, 'The file could not be deleted.')
    if (!response.ok) return setStatus(data.error || 'Could not delete file.')
    setFiles(current => current.filter(entry => entry.id !== item.id)); setStatus('File deleted.')
  }
  const removeDocumentConfirmed = async item => {
    const response = await fetch(`/api/workspaces/${workspaceId}/documents/${item.id}/`, { method: 'DELETE', credentials: 'include', headers: await csrf(headers(workspaceId)) })
    if (!response.ok) return setStatus('Could not delete item.')
    setDocuments(current => current.filter(entry => entry.id !== item.id)); setSelected(null); setStatus('Item deleted.')
  }

  const items = [
    ...documents.map(item => ({ ...item, itemType: item.kind, owner: members.find(member => member.id === item.created_by), modified: item.updated_at })),
    ...files.map(item => ({ ...item, title: item.original_name, itemType: 'file', modified: item.created_at, owner: { first_name: item.uploaded_by } })),
  ].filter(item => (category === 'all' || item.itemType === category) && item.title.toLowerCase().includes(query.toLowerCase()))
    .sort((a, b) => sort === 'name' ? a.title.localeCompare(b.title) : sort === 'size' ? (b.size || 0) - (a.size || 0) : String(b.modified || '').localeCompare(String(a.modified || '')))
  // What uploaded files take up. Documents, decks and sheets are stored as text
  // in the database and are not counted here.
  const storageBytes = files.reduce((total, file) => total + (file.size || 0), 0)
  const storageLabel = storageBytes >= 1048576 ? `${(storageBytes / 1048576).toFixed(1)} MB` : `${Math.ceil(storageBytes / 1024)} KB`

  if (selected) {
    const canEdit = selected.permission === 'edit'
    const canComment = ['comment', 'edit'].includes(selected.permission)
    const updateSlide = patch => { setSlides(current => current.map((slide, index) => index === activeSlide ? { ...slide, ...patch } : slide)); setDirty(true) }
    const duplicateSlide = index => { setSlides(current => [...current.slice(0, index + 1), { ...structuredClone(current[index]), title: `${current[index].title || `Slide ${index + 1}`} copy` }, ...current.slice(index + 1)]); setActiveSlide(index + 1); setDirty(true) }
    // A deck always keeps one slide, so removing the last one empties it rather
    // than leaving the editor with nothing to render.
    const deleteSlide = index => {
      setSlides(current => current.length <= 1 ? [{ title: 'New slide', body: '' }] : current.filter((slide, slideIndex) => slideIndex !== index))
      setActiveSlide(current => Math.max(0, current > index ? current - 1 : Math.min(current, slides.length - 2)))
      setDirty(true)
    }
    return <section className="workspace-view file-editor-view">{deleteTarget && <FileDeleteDialog target={deleteTarget} onCancel={() => setDeleteTarget(null)} onConfirm={() => confirmDelete().catch(error => setStatus(error.message || 'Delete failed.'))} />}{restoreTarget && <FileRestoreDialog target={restoreTarget} onCancel={() => setRestoreTarget(null)} onConfirm={() => confirmRestoreRevision().catch(error => setStatus(error.message || 'Restore failed.'))} />}
      <div className="file-editor-commandbar">{onExit && <button type="button" className="secondary-button file-editor-exit" onClick={onExit}><ChevronLeft size={15} /> {exitLabel || 'Back'}</button>}<button type="button" className="secondary-button" onClick={() => setSelected(null)}>All files</button><input className="file-editor-title" value={selected.title} onChange={event => { setSelected(current => ({ ...current, title: event.target.value })); setDirty(true) }} readOnly={!canEdit} /><span className={`file-save-status ${dirty ? 'is-dirty' : ''}`} role="status">{canEdit ? (status || 'Saved') : `Read only (${selected.permission || 'view'})`}</span><button type="button" className="secondary-button" onClick={() => setCommentsOpen(current => !current)}><MessageSquare size={15} /> Comments ({comments.filter(item => !item.resolved).length})</button><button type="button" className="secondary-button" onClick={() => openHistory().catch(() => setStatus('Version history could not be loaded.'))}><History size={15} /> History</button>{selected.kind === 'presentation' && <button type="button" className="secondary-button" onClick={() => setPresenting(true)}><Presentation size={15} /> Present</button>}{canEdit && <><button type="button" className="primary-button" onClick={() => setShareOpen(current => !current)}><Share2 size={15} /> Share</button><button type="button" className="secondary-button" onClick={saveDocument} disabled={busy}><Save size={15} /> Save</button><button type="button" className="file-delete-button" onClick={removeDocument} aria-label="Delete"><Trash2 size={16} /></button></>}</div>
      {conflict && <div className="document-conflict-banner" role="alert"><strong>This document changed while you were editing.</strong><span>{conflict.title} was saved by someone else. Autosave is paused so your work is not lost.</span><button type="button" className="secondary-button" onClick={() => discardConflict().catch(() => setStatus('Could not reload the document.'))}>Discard mine and reload</button><button type="button" className="primary-button" onClick={overwriteConflict}>Keep mine and overwrite</button></div>}
      <div className={`file-editor-layout ${(commentsOpen || shareOpen || historyOpen) ? 'has-review-panel' : ''}`}>
        {selected.kind === 'presentation' && <aside className="slide-rail">{canEdit && <button type="button" className="secondary-button" onClick={() => { setSlides(current => [...current, { title: `Slide ${current.length + 1}`, body: '' }]); setActiveSlide(slides.length); setDirty(true) }}><Plus size={14} /> Slide</button>}{slides.map((slide, index) => <button type="button" draggable={canEdit} className={index === activeSlide ? 'active' : ''} onClick={() => setActiveSlide(index)} onDragStart={() => { draggedSlideIndex.current = index }} onDragOver={event => { if (canEdit) event.preventDefault() }} onDrop={() => { const source = draggedSlideIndex.current; if (!canEdit || source === null || source === index) return; setSlides(current => { const reordered = [...current]; const [moved] = reordered.splice(source, 1); reordered.splice(index, 0, moved); return reordered }); setActiveSlide(index); setDirty(true); draggedSlideIndex.current = null }} key={index}><span>{index + 1}</span><strong>{slide.title || `Slide ${index + 1}`}</strong>{canEdit && <span className="slide-rail-actions"><span role="button" tabIndex={0} className="slide-rail-action" title="Duplicate slide" aria-label={`Duplicate slide ${index + 1}`} onClick={event => { event.stopPropagation(); duplicateSlide(index) }} onKeyDown={event => { if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); event.stopPropagation(); duplicateSlide(index) } }}><Plus size={12} /></span><span role="button" tabIndex={0} className="slide-rail-action" title="Delete slide" aria-label={`Delete slide ${index + 1}`} onClick={event => { event.stopPropagation(); deleteSlide(index) }} onKeyDown={event => { if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); event.stopPropagation(); deleteSlide(index) } }}><X size={12} /></span></span>}</button>)}</aside>}
        <main className={selected.kind === 'presentation' ? 'presentation-canvas' : selected.kind === 'spreadsheet' ? 'spreadsheet-canvas' : 'document-canvas'}>{selected.kind === 'presentation' ? <PresentationSlideEditor slide={slides[activeSlide] || { title: '', body: '' }} onChange={nextSlide => updateSlide(nextSlide)} readOnly={!canEdit} workspaceId={workspaceId} onStatus={setStatus} /> : selected.kind === 'spreadsheet' ? <SpreadsheetEditor workspaceId={workspaceId} documentId={selected.id} value={spreadsheetData} onChange={value => { setSpreadsheetData(value); setDirty(true) }} onImport={value => { setSpreadsheetData(value); setDirty(true) }} readOnly={!canEdit} /> : <DocumentEditorSurface value={documentHtml} onChange={value => { setDocumentHtml(value); setDirty(true) }} readOnly={!canEdit} />}</main>
        {(commentsOpen || shareOpen || historyOpen) && <aside className="document-review-panel">{historyOpen && <><h3>Version history</h3><div className="document-revision-list">{revisions.map(revision => <article key={revision.id}><strong>{formatDateTime(revision.created_at)}</strong><span>{revision.created_by}</span>{canEdit && <button type="button" onClick={() => restoreRevision(revision).catch(() => setStatus('Could not restore that version.'))}>Restore</button>}</article>)}</div>{!revisions.length && <p className="workspace-inline-status">No earlier versions yet.</p>}</>}{shareOpen && <><h3>Share</h3><form onSubmit={shareDocument}><AppSelect className="w-full" name="shareUserId" value={shareUserId} onChange={event => setShareUserId(event.target.value)} required><option value="">Choose a team member</option>{members.map(member => <option key={member.id} value={member.id}>{[member.first_name, member.last_name].filter(Boolean).join(' ') || member.email}</option>)}</AppSelect><AppSelect className="w-full" value={sharePermission} onChange={event => setSharePermission(event.target.value)}><option value="view">Can view</option><option value="comment">Can comment</option><option value="edit">Can edit</option></AppSelect><button className="primary-button">Share</button></form>{shares.map(share => <div className="document-share-row" key={share.id}><strong>{share.user_name}</strong><span>{share.permission}</span></div>)}</>}{commentsOpen && <><h3>Review comments</h3><div className="document-comment-list">{comments.map(comment => <article className={comment.resolved ? 'resolved' : ''} key={comment.id}><strong>{comment.author_name}</strong><span>{formatDateTime(comment.created_at)}{comment.anchor?.slide ? `, Slide ${comment.anchor.slide}` : ''}</span><p><LinkedText text={comment.body} /></p>{canComment && <button type="button" onClick={() => resolveComment(comment)}>{comment.resolved ? 'Reopen' : 'Resolve'}</button>}</article>)}</div>{canComment ? <form onSubmit={addComment}><MentionPicker members={members} value={commentDraft} onChange={setCommentDraft} currentUserId={currentUserId}>{inputRef => <textarea ref={inputRef} value={commentDraft} onChange={event => setCommentDraft(event.target.value)} placeholder="Add a review comment..." />}</MentionPicker><button className="primary-button">Comment</button></form> : <p className="workspace-inline-status">View-only access does not allow comments.</p>}</>}</aside>}
      </div>
      {presenting && selected.kind === 'presentation' && <PresentationPlayer slides={slides} startIndex={activeSlide} onClose={() => setPresenting(false)} />}
      {preview && <FilePreview file={preview} onClose={() => setPreview(null)} />}
    </section>
  }

  const typeLabel = itemType => itemType === 'presentation' ? 'Presentation' : itemType === 'document' ? 'Document' : itemType === 'spreadsheet' ? 'Spreadsheet' : 'Uploaded file'
  // Uploads open in the viewer rather than a browser tab, so a reader who came
  // for a glance at a PDF is never taken out of the app.
  const openItem = item => item.itemType === 'file' ? setPreview({ url: item.url, name: item.title }) : openDocument(item)
  return <section
    className={`workspace-view files-browser-view ${dragActive ? 'is-drop-target' : ''}`}
    onDragOver={event => { event.preventDefault(); setDragActive(true) }}
    onDragLeave={event => { if (event.currentTarget === event.target) setDragActive(false) }}
    onDrop={event => { event.preventDefault(); setDragActive(false); uploadFiles(event.dataTransfer?.files) }}
  >{preview && <FilePreview file={preview} onClose={() => setPreview(null)} />}{onExit && <button type="button" className="secondary-button files-browser-back" onClick={onExit}><ChevronLeft size={15} /> {exitLabel || 'Back'}</button>}{deleteTarget && <FileDeleteDialog target={deleteTarget} onCancel={() => setDeleteTarget(null)} onConfirm={() => confirmDelete().catch(error => setStatus(error.message || "Delete failed."))} />}<div className="files-browser-heading"><div><p className="eyebrow">Workspace resources</p><h2>Files</h2><p>Browse documents, presentations, and uploads.</p><span className="files-storage" title="Space used by uploaded files">Uploads use {storageLabel}</span></div><div className="files-create-actions"><button type="button" className="secondary-button" onClick={() => createDocument('document')}><FileText size={15} /> New document</button><button type="button" className="secondary-button" onClick={() => createDocument('presentation')}><Presentation size={15} /> New presentation</button><button type="button" className="secondary-button" onClick={() => createDocument('spreadsheet')}><Table2 size={15} /> New spreadsheet</button><label className="primary-button"><Upload size={15} /> Upload<input type="file" hidden multiple onChange={upload} /></label></div></div>{status && <Alert tone="info" compact className="files-status-alert">{status}</Alert>}<div className="files-browser-toolbar"><div className="files-categories">{[['all', 'All'], ['document', 'Documents'], ['presentation', 'Presentations'], ['spreadsheet', 'Spreadsheets'], ['file', 'Uploads']].map(([value, label]) => <button type="button" className={category === value ? 'active' : ''} onClick={() => setCategory(value)} key={value}>{label}</button>)}</div><label className="files-sort"><span className="sr-only">Sort files</span><select value={sort} onChange={event => setSort(event.target.value)} aria-label="Sort files"><option value="newest">Newest first</option><option value="name">Name</option><option value="size">Largest first</option></select></label><label className="files-search"><Search size={15} /><input value={query} onChange={event => setQuery(event.target.value)} placeholder="Search files" aria-label="Search files" /></label><div className="files-view-switch"><button type="button" className={viewMode === 'grid' ? 'active' : ''} onClick={() => setViewMode('grid')} aria-label="Thumbnail view"><Grid3X3 size={16} /></button><button type="button" className={viewMode === 'table' ? 'active' : ''} onClick={() => setViewMode('table')} aria-label="Table view"><Table2 size={16} /></button></div></div>{viewMode === 'grid' ? <div className="files-thumbnail-grid">{items.map(item => <div className="files-thumbnail-tile" key={`${item.itemType}-${item.id}`}><button type="button" onClick={() => openItem(item)}><span className={`file-thumbnail file-thumbnail-${item.itemType}`}>{item.itemType === 'presentation' ? <Presentation size={38} /> : item.itemType === 'spreadsheet' ? <Table2 size={38} /> : <FileText size={38} />}</span><strong>{item.title}</strong><small>{typeLabel(item.itemType)} · {formatDate(item.modified)}</small></button>{item.itemType === 'file' && <button type="button" className="files-tile-delete" onClick={() => removeFile(item)} aria-label={`Delete ${item.title}`} title="Delete"><Trash2 size={14} /></button>}</div>)}</div> : <div className="files-table-wrap"><table className="files-table"><thead><tr><th>Name</th><th>Type</th><th>Owner</th><th>Modified</th><th>Size</th><th><span className="visually-hidden">Actions</span></th></tr></thead><tbody>{items.map(item => <tr key={`${item.itemType}-${item.id}`} tabIndex={0} role="button" aria-label={`Open ${item.title}`} onClick={() => openItem(item)} onKeyDown={event => { if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); openItem(item) } }}><td><span>{item.itemType === 'presentation' ? <Presentation size={17} /> : item.itemType === 'spreadsheet' ? <Table2 size={17} /> : <FileText size={17} />}</span>{item.title}</td><td>{typeLabel(item.itemType)}</td><td>{item.owner ? [item.owner.first_name, item.owner.last_name].filter(Boolean).join(' ') || item.owner.email : '-'}</td><td>{formatDateTime(item.modified)}</td><td>{item.size ? `${Math.ceil(item.size / 1024)} KB` : '-'}</td><td>{item.itemType === 'file' && <button type="button" className="files-row-delete" onClick={event => { event.stopPropagation(); removeFile(item) }} aria-label={`Delete ${item.title}`} title="Delete"><Trash2 size={15} /></button>}</td></tr>)}</tbody></table></div>}{!items.length && <div className="files-empty">No matching files.</div>}</section>
}

// The flyout unmounts every time it closes, so the transcript is kept in
const AI_STARTER_PROMPTS = [
  ['What needs my attention?', ListOrdered],
  ['Summarise this week', History],
  ['Draft a task', Plus],
]
// What the reader is told once a confirmation has been answered. One action
// keeps the single-line wording the transcript has always used; a list is listed,
// because "Done. 9 actions" alone would not say which nine. What did not go
// through is written down too: the error banner is gone by the next message, and
// the transcript is what both the reader and Zuri look back at.
function describeDecision(decision, outcomes) {
  const verb = decision === 'confirm' ? 'Done' : 'Cancelled'
  const done = outcomes.filter(outcome => outcome.ok)
  const failed = outcomes.filter(outcome => !outcome.ok)
  const parts = []
  if (done.length && outcomes.length === 1) parts.push(`${verb}. ${done[0].summary}`)
  else if (done.length) {
    const label = done.length === outcomes.length
      ? `${done.length} actions`
      : `${done.length} of ${outcomes.length} actions`
    parts.push(`${verb}. ${label}:\n${done.map(outcome => `- ${outcome.summary}`).join('\n')}`)
  }
  if (failed.length) {
    parts.push(`Not ${decision === 'confirm' ? 'applied' : 'cancelled'}:\n${failed.map(outcome => `- ${outcome.summary}: ${outcome.message}`).join('\n')}`)
  }
  return parts.join('\n\n')
}

// The formats Zuri can hand to a provider as a picture. Deliberately the same
// list the server will send: BMP and TIFF are still read, but as text, and
// telling someone their TIFF was sent as an image would be wrong.
const IMAGE_ATTACHMENT_PATTERN = /\.(png|jpe?g|gif|webp)$/i

export function isImageAttachment(name) {
  return IMAGE_ATTACHMENT_PATTERN.test(String(name || ''))
}

// A delete is permanent, so its card says so and its button names what it does.
const isDeleteAction = entry => /\.delete$/.test(String(entry?.kind || ''))

// What a sent message shows for its file. An image gets its thumbnail; anything
// else - a PDF, a spreadsheet, an image whose preview will not load - gets a
// named chip, so the reader can always tell a file went with the message.
function SentAttachment({ attachment }) {
  const [broken, setBroken] = useState(false)
  if (attachment.url && isImageAttachment(attachment.name) && !broken) {
    return <img className="ai-chat-thumb" src={attachment.url} alt={attachment.name} onError={() => setBroken(true)} />
  }
  return <span className="ai-chat-sent-file" title={attachment.name}><FileText size={14} aria-hidden="true" /><span>{attachment.name}</span></span>
}

// Whether the search happened is a fact about the request, like the file's fate.
function describeSearch(info) {
  if (!info) return ''
  if (!info.ok) return `Web search did not work: ${info.reason}`
  const count = info.sources?.length || 0
  return count ? `Searched the web: ${count} ${count === 1 ? 'source' : 'sources'}.` : 'Searched the web and found nothing.'
}

// What happened to an attached file is a fact about the request, not something to
// hope the model volunteers, so the server reports it and the composer says it.
export function describeDocument(info) {
  if (!info || !info.name) return ''
  if (!info.ok) return `${info.name}: ${info.reason || 'that file could not be read.'}`
  if (info.image) return `Sent ${info.name} to Zuri as an image.`
  const parts = []
  const counts = info.redacted || {}
  const redacted = Object.values(counts).reduce((total, count) => total + count, 0)
  if (redacted) parts.push(`${redacted} piece${redacted === 1 ? '' : 's'} of personal data replaced with placeholders`)
  if (info.truncated) parts.push('only the first part was read because the file is very long')
  return parts.length ? `Read ${info.name}. ${parts.join(', and ')}.` : `Read ${info.name}.`
}

// The conversation, its storage, and every request it makes. The docked window
// and the Zuri page are two layouts over this one implementation: the ask,
// confirm and clear behaviour in two places would drift, and both read the same
// stored transcript, so neither may hold its own copy of it.
function useAssistantConversation(workspaceId, transcriptRef) {
  const [provider, setProvider] = useState('openai'); const [message, setMessage] = useState(''); const [error, setError] = useState('')
  const [attachment, setAttachment] = useState(null); const [attaching, setAttaching] = useState(false); const [documentNote, setDocumentNote] = useState('')
  const [saved, setSaved] = useState(() => readAssistantState(workspaceId))
  const { chatId, turns, pending: pendingActions, archive, folders, folder: currentFolder, busy, unsaved, undoable } = saved
  const [clearConfirm, setClearConfirm] = useState(null)
  const [historyOpen, setHistoryOpen] = useState(false)
  const [streaming, setStreaming] = useState('')
  // Off until asked for: a search sends the message outside the workspace.
  const [webSearch, setWebSearch] = useState(false)
  useEffect(() => {
    const show = () => setStreaming(readArriving(chatId))
    const arrived = event => { if (event.detail === workspaceId) show() }
    window.addEventListener(AI_STREAM_EVENT, arrived)
    show()
    return () => window.removeEventListener(AI_STREAM_EVENT, arrived)
  }, [workspaceId, chatId])
  useEffect(() => {
    const refresh = () => setSaved(readAssistantState(workspaceId))
    const changed = event => { if (event.detail === workspaceId) refresh() }
    const retry = () => saveChats(workspaceId)
    window.addEventListener(AI_CHANGED_EVENT, changed)
    window.addEventListener('storage', refresh)
    window.addEventListener('online', retry)
    setHistoryOpen(false)
    fileOpenChat(workspaceId)
    refresh()
    loadChats(workspaceId).then(retry)
    return () => {
      window.removeEventListener(AI_CHANGED_EVENT, changed)
      window.removeEventListener('storage', refresh)
      window.removeEventListener('online', retry)
    }
  }, [workspaceId])
  useLayoutEffect(() => {
    const transcript = transcriptRef.current
    if (!transcript) return
    transcript.scrollTop = transcript.scrollHeight
  }, [turns, busy, streaming, pendingActions, documentNote, error])
  useEffect(() => { fetch(`/api/workspaces/${workspaceId}/ai/settings/`, { credentials: 'include', headers: headers(workspaceId) }).then(r => r.json()).then(result => { if (result.settings) setProvider(result.settings.ai_default_provider || 'openai'); else setError(result.error || 'Zuri is unavailable.') }).catch(() => setError('Zuri is unavailable.')) }, [workspaceId])
  const attachFile = event => {
    const chosen = event.target.files?.[0]
    event.target.value = ''
    return attachChosenFile(chosen)
  }
  // A screenshot pasted into the message box is attached the way a chosen file is,
  // and goes to the model as a picture it can read. Text pastes are left alone.
  const pasteFile = event => {
    const pasted = Array.from(event.clipboardData?.files || [])[0]
    if (!pasted) return
    event.preventDefault()
    // Clipboard images are all called "image.png"; say when this one was taken.
    const stamp = new Date().toISOString().replace('T', ' ').replace(/\.\d+Z$/, '').replace(/:/g, '.')
    const named = pasted.type.startsWith('image/') && /^image\.\w+$/i.test(pasted.name || 'image.png')
      ? new File([pasted], `Screenshot ${stamp}.${(pasted.type.split('/')[1] || 'png').replace('jpeg', 'jpg')}`, { type: pasted.type })
      : pasted
    return attachChosenFile(named)
  }
  const attachChosenFile = async chosen => {
    if (!chosen || attaching) return
    setAttaching(true)
    setError('')
    setDocumentNote('')
    try {
      const body = new FormData(); body.append('file', chosen)
      const response = await fetch(`/api/workspaces/${workspaceId}/files/`, { method: 'POST', credentials: 'include', headers: await csrf(headers(workspaceId)), body })
      const result = await readJsonResponse(response, 'That file could not be attached.')
      if (!response.ok) throw new Error(result.error || 'That file could not be attached.')
      setAttachment({ id: result.file.id, name: result.file.original_name || chosen.name, url: result.file.url || '' })
    } catch (uploadError) {
      setError(uploadError.message)
    } finally {
      setAttaching(false)
    }
  }
  const ask = async event => {
    event.preventDefault()
    // A file on its own is a complete request, and every provider rejects an empty
    // user turn, so the attachment implies the question.
    const asked = message.trim() || (attachment ? `Summarise ${attachment.name}` : '')
    if (busy || !asked) return
    // Show the question immediately and clear the box, so the transcript reads
    // like a conversation instead of the answer appearing with no prompt.
    const history = turns.slice(-AI_CONTEXT_TURNS)
    // The attachment rides on the turn so the transcript can show what was sent
    // with it. Only role and content are replayed to the provider, so the extra
    // key is dropped before it leaves the browser.
    const askedIn = chatId
    appendTurn(workspaceId, askedIn, {
      role: 'user',
      content: asked,
      ...(attachment ? { attachment: { name: attachment.name, url: attachment.url } } : {}),
    })
    setMessage('')
    setChatBusy(workspaceId, askedIn, true)
    setError('')
    setDocumentNote('')
    try {
      // So "tomorrow at ten" means ten where the reader is.
      const payload = { message: asked, provider, history, timezone: Intl.DateTimeFormat().resolvedOptions().timeZone, stream: true }
      if (attachment) payload.file_id = attachment.id
      if (webSearch) payload.web_search = true
      const response = await fetch(`/api/workspaces/${workspaceId}/ai/chat/`, { method: 'POST', credentials: 'include', headers: await csrf({ ...headers(workspaceId), 'Content-Type': 'application/json' }), body: JSON.stringify(payload) })
      const result = response.ok && isReplyStream(response)
        ? await readReplyStream(response, text => setArriving(workspaceId, askedIn, text))
        : await response.json()
      if (!response.ok) throw new Error(result.error || 'Zuri is unavailable.')
      // Held until the turn succeeds, so a failed request can simply be retried.
      // It is also held when the batch cap left proposals out: the file is what the
      // next batch is read from, so "continue" needs it attached again.
      // Zuri offers the next batch in words when it stopped short on its own, so
      // the answer is read for that as well as the server's count.
      const moreToCome = result.dropped > 0 || /\breply\s+["“]?continue\b/i.test(result.answer || '')
      if (moreToCome && attachment) setMessage('continue')
      else setAttachment(null)
      setDocumentNote([describeDocument(result.document), describeSearch(result.web_search)].filter(Boolean).join(' '))
      appendTurn(workspaceId, askedIn, { role: 'assistant', content: result.answer })
      if (result.pending_actions?.length) {
        const replaced = readPending(workspaceId, askedIn).length
        if (replaced) appendTurn(workspaceId, askedIn, { role: 'assistant', content: `${replaced} earlier proposed ${replaced === 1 ? 'change was' : 'changes were'} not confirmed and ${replaced === 1 ? 'has' : 'have'} been replaced by this new set.` })
        setPending(workspaceId, askedIn, result.pending_actions)
      }
      if (result.action_error) setError(result.action_error)
    } catch (requestError) {
      // The question stays in the transcript: retyping it to retry would be worse.
      setError(requestError.message)
    } finally {
      setArriving(workspaceId, askedIn, '')
      setChatBusy(workspaceId, askedIn, false)
    }
  }
  // A list is confirmed one entry at a time - each is its own proposal, and the
  // server only ever executes the one it was asked about. A failure on one entry
  // is recorded against it and the rest still go through, so a single bad row
  // cannot cost the reader the whole list.
  // One decision on any number of proposals. Several go in a single request, so
  // the people they affect hear about the batch once.
  const sendDecision = async (ids, decision) => {
    const single = ids.length === 1
    const response = await fetch(`/api/workspaces/${workspaceId}/ai/actions/${single ? ids[0] : 'batch'}/`, {
      method: 'POST',
      credentials: 'include',
      headers: await csrf({ ...headers(workspaceId), 'Content-Type': 'application/json' }),
      body: JSON.stringify(single ? { decision } : { decision, ids }),
    })
    const result = await response.json()
    if (single) return [{ id: ids[0], ok: response.ok, error: result.error, action: result.action }]
    if (!response.ok) throw new Error(result.error || 'The workspace action could not be completed.')
    return result.results
  }
  // Each proposal succeeds or fails on its own, so a single bad row cannot cost
  // the reader the whole list. Whatever was not chosen stays on the card.
  const resolvePendingActions = async (decision, chosen = pendingActions) => {
    if (!chosen.length || busy) return
    const askedIn = chatId
    setChatBusy(workspaceId, askedIn, true)
    setError('')
    let replies
    try {
      replies = await sendDecision(chosen.map(entry => entry.id), decision)
    } catch (requestError) {
      // The list stays on screen: whatever ran ran, and a retry is idempotent.
      setError(requestError.message)
      setChatBusy(workspaceId, askedIn, false)
      return
    }
    const applied = []
    const outcomes = chosen.map(entry => {
      const reply = replies.find(item => item.id === entry.id) || { ok: false }
      const action = reply.action
      if (decision === 'confirm' && reply.ok) {
        if (action?.kind === 'memo.create') window.dispatchEvent(new Event('workspace:memos-changed'))
        if (action?.kind === 'article.create') window.dispatchEvent(new Event('workspace:articles-changed'))
        const deleted = action?.kind === 'task.delete' ? action.result?.restore : null
        if (deleted || action?.result?.undo) applied.push({ id: entry.id, kind: action.kind, title: deleted?.title || action.summary || entry.summary, at: Date.now() })
      }
      return {
        id: entry.id,
        summary: action?.summary || entry.summary,
        ok: reply.ok,
        // Answered for either way, so it is no longer waiting on this card:
        // the endpoint returns the action with its settled status.
        resolved: reply.ok || Boolean(action && action.status !== 'pending'),
        message: reply.ok ? '' : (reply.error || 'The workspace action could not be completed.'),
      }
    })
    if (applied.length) setUndoable(workspaceId, applied)
    if (decision === 'confirm' && outcomes.some(outcome => outcome.ok)) window.dispatchEvent(new Event('workspace:data-changed'))
    const content = describeDecision(decision, outcomes)
    if (content) appendTurn(workspaceId, askedIn, { role: 'assistant', content })
    const settled = new Set(outcomes.filter(outcome => outcome.resolved).map(outcome => outcome.id))
    setPending(workspaceId, askedIn, pendingActions.filter(entry => !settled.has(entry.id)))
    // Distinct messages only: twenty entries failing the same way is one thing
    // to say, not twenty copies of it.
    const failures = [...new Set(outcomes.filter(outcome => !outcome.ok).map(outcome => outcome.message))]
    if (failures.length) setError(failures.join(' '))
    setChatBusy(workspaceId, askedIn, false)
  }
  const resetComposer = () => { setMessage(''); setAttachment(null); setDocumentNote(''); setError(''); setWebSearch(false) }
  // Clearing deletes the open chat. The unconfirmed proposal is left to expire
  // server-side rather than cancelled - it can only run on a confirm, and this
  // button just took away the card that offers one.
  const clearConversation = () => {
    if (busy) return
    new Promise(resolve => setClearConfirm({
      title: 'Clear conversation',
      message: 'This deletes this chat from your history, along with any proposed action. It cannot be undone.',
      confirmLabel: 'Clear',
      cancelLabel: 'Keep',
      resolve,
    })).then(confirmed => {
      if (!confirmed) return
      deleteStoredChat(workspaceId, chatId)
      resetComposer()
    })
  }
  const undoChanges = async () => {
    if (!undoable.length || busy) return
    const askedIn = chatId
    setChatBusy(workspaceId, askedIn, true)
    setError('')
    let replies
    try {
      replies = await sendDecision(undoable.map(entry => entry.id), 'undo')
    } catch (requestError) {
      setError(requestError.message)
      setChatBusy(workspaceId, askedIn, false)
      return
    }
    const done = undoable.filter(entry => replies.find(reply => reply.id === entry.id)?.ok)
    setUndoable(workspaceId, [])
    if (done.length) {
      window.dispatchEvent(new Event('workspace:data-changed'))
      const content = done.every(entry => entry.kind === 'task.delete')
        ? `Restored ${done.length} ${done.length === 1 ? 'task' : 'tasks'}. Comments, history and attachments are not restored.`
        : `Undone. ${done.length} ${done.length === 1 ? 'change' : 'changes'}:\n${done.map(entry => `- ${entry.title}`).join('\n')}`
      appendTurn(workspaceId, askedIn, { role: 'assistant', content })
    }
    const failures = [...new Set(replies.filter(reply => !reply.ok).map(reply => reply.error || 'That change could not be undone.'))]
    if (failures.length) setError(failures.join(' '))
    setChatBusy(workspaceId, askedIn, false)
  }
  const dismissUndo = () => setUndoable(workspaceId, [])
  const newChat = () => {
    if (busy) return
    startNewChat(workspaceId)
    resetComposer()
    setHistoryOpen(false)
  }
  const openChat = id => {
    if (busy) return
    if (id !== chatId) {
      openStoredChat(workspaceId, id)
      resetComposer()
    }
    setHistoryOpen(false)
  }
  const deleteChat = id => {
    const chat = archive.find(entry => entry.id === id)
    if (!chat || (busy && id === chatId)) return
    new Promise(resolve => setClearConfirm({
      title: 'Delete chat',
      message: `This removes "${chat.title}" from your chat history. It cannot be undone.`,
      confirmLabel: 'Delete',
      cancelLabel: 'Keep',
      resolve,
    })).then(confirmed => { if (confirmed) deleteStoredChat(workspaceId, id) })
  }
  const moveChat = (id, folder) => moveStoredChat(workspaceId, id, folder)
  const createFolder = name => {
    const clean = String(name || '').replace(/\s+/g, ' ').trim().slice(0, AI_FOLDER_NAME_LIMIT)
    if (!clean) return ''
    const existing = folders.find(folder => folder.toLowerCase() === clean.toLowerCase())
    if (existing) return existing
    if (folders.length >= AI_FOLDER_LIMIT) { setError(`You can keep up to ${AI_FOLDER_LIMIT} folders.`); return '' }
    addFolder(workspaceId, clean)
    return clean
  }
  const deleteFolder = name => removeFolder(workspaceId, name)
  return {
    turns, streaming, webSearch, setWebSearch, pendingActions, message, setMessage, error, busy, attachment, setAttachment, attaching, documentNote,
    attachFile, pasteFile, ask, resolvePendingActions, clearConversation, clearConfirm, setClearConfirm,
    canClear: !busy && (turns.length > 0 || pendingActions.length > 0),
    archive, folders, currentFolder, chatId, unsaved, historyOpen, setHistoryOpen, undoable, undoChanges, dismissUndo,
    newChat, openChat, deleteChat, moveChat, createFolder, deleteFolder,
    canStartNew: !busy && (turns.length > 0 || pendingActions.length > 0),
  }
}

// Copies a message as typed. A reply also goes as formatted text, so a table
// pasted into a document or an email stays a table.
function CopyMessageButton({ turn }) {
  const [state, setState] = useState('idle')
  const timer = useRef(null)
  useEffect(() => () => clearTimeout(timer.current), [])
  const copy = async () => {
    let next = 'copied'
    try {
      if (turn.role === 'assistant' && window.ClipboardItem && navigator.clipboard.write) {
        const html = cleanHtml(renderAssistantMarkdown(turn.content))
        await navigator.clipboard.write([new window.ClipboardItem({
          'text/html': new Blob([html], { type: 'text/html' }),
          'text/plain': new Blob([turn.content], { type: 'text/plain' }),
        })])
      } else await navigator.clipboard.writeText(turn.content)
    } catch {
      next = 'failed'
    }
    setState(next)
    clearTimeout(timer.current)
    timer.current = setTimeout(() => setState('idle'), 2000)
  }
  const whose = turn.role === 'user' ? 'your message' : "Zuri's reply"
  const label = state === 'copied' ? 'Copied' : state === 'failed' ? 'Could not copy' : `Copy ${whose}`
  return <button type="button" className={`ai-chat-copy is-${state}`} onClick={copy} aria-label={label} title={label}>
    {state === 'copied' ? <Check size={13} aria-hidden="true" /> : <Copy size={13} aria-hidden="true" />}
    {state !== 'idle' && <span>{label}</span>}
  </button>
}

// The proposals waiting on an answer. A list can be accepted in part: untick what
// should not happen, or a whole group such as one person's assignments.
function PendingActionsCard({ actions, busy, onDecide }) {
  const [skipped, setSkipped] = useState(() => new Set())
  const single = actions.length === 1
  const chosen = actions.filter(entry => single || !skipped.has(entry.id))
  const destructive = actions.some(isDeleteAction)
  const deleting = chosen.some(isDeleteAction)
  const every = chosen.length === actions.length
  const groups = [...actions.reduce((found, entry) => {
    const name = entry.group || 'Changes'
    return found.set(name, [...(found.get(name) || []), entry])
  }, new Map())]
  const include = (entries, wanted) => setSkipped(current => {
    const next = new Set(current)
    for (const entry of entries) {
      if (wanted) next.delete(entry.id)
      else next.add(entry.id)
    }
    return next
  })
  let confirmLabel = single ? 'Confirm' : every ? 'Confirm all' : `Confirm ${chosen.length} selected`
  if (deleting) confirmLabel = single ? 'Delete permanently' : every ? 'Delete all permanently' : `Confirm ${chosen.length} selected, with deletions`
  return <div className={`ai-action-card${destructive ? ' is-destructive' : ''}`} role="group" aria-label={single ? 'Proposed workspace action' : 'Proposed workspace actions'}>
    <div className="ai-action-copy">
      <span>
        {destructive ? <Trash2 size={15} /> : <Sparkles size={15} />}
        {destructive ? 'Permanent delete - please confirm' : single ? 'Proposed action' : `${actions.length} proposed actions`}
      </span>
      {single
        ? <strong>{actions[0].summary}</strong>
        : <div className="ai-action-groups">
          {groups.map(([name, entries]) => {
            const picked = entries.filter(entry => !skipped.has(entry.id)).length
            return <section key={name}>
              {groups.length > 1 && <label className="ai-action-group">
                <input type="checkbox" checked={picked === entries.length} ref={box => { if (box) box.indeterminate = picked > 0 && picked < entries.length }} onChange={event => include(entries, event.target.checked)} disabled={busy} />
                <span>{name} ({entries.length})</span>
              </label>}
              <ul className="ai-action-list">
                {entries.map(entry => <li key={entry.id}>
                  <label>
                    <input type="checkbox" checked={!skipped.has(entry.id)} onChange={event => include([entry], event.target.checked)} disabled={busy} />
                    <span>{entry.summary}</span>
                  </label>
                </li>)}
              </ul>
            </section>
          })}
        </div>}
    </div>
    <div className="ai-action-buttons">
      <button type="button" className="secondary-button" onClick={() => onDecide('cancel', actions)} disabled={busy}>{single ? 'Cancel' : 'Cancel all'}</button>
      <button type="button" className={`primary-button${deleting ? ' is-destructive' : ''}`} onClick={() => onDecide('confirm', chosen)} disabled={busy || !chosen.length}>{deleting ? <Trash2 size={15} /> : <Check size={15} />} {confirmLabel}</button>
    </div>
  </div>
}

function UndoCard({ entries, busy, onUndo, onDismiss }) {
  const count = entries.length
  const deletes = entries.every(entry => entry.kind === 'task.delete')
  const message = deletes
    ? `${count === 1 ? `Deleted "${entries[0].title}".` : `Deleted ${count} tasks.`} They can be put back for 24 hours, without comments or attachments.`
    : `${count} ${count === 1 ? 'change' : 'changes'} applied. You can undo ${count === 1 ? 'it' : 'them'} for 24 hours.`
  return <div className="ai-undo-card" role="status">
    <span>{message}</span>
    <div className="ai-undo-buttons">
      <button type="button" className="secondary-button" onClick={onDismiss} disabled={busy}>Dismiss</button>
      <button type="button" className="secondary-button" onClick={onUndo} disabled={busy}>Undo</button>
    </div>
  </div>
}

const AI_UNSAVED_NOTE = 'Not saved to your account yet. Your chats are kept in this browser and saving will be retried.'

// Every chat, the open one included, newest first. A folder is just a name - a
// project, a client, a topic - and filing is optional: whatever has no folder
// sits under Unfiled.
function AssistantHistory({ conversation }) {
  const { archive, folders, currentFolder, chatId, unsaved, setHistoryOpen, openChat, deleteChat, moveChat, createFolder, deleteFolder, error } = conversation
  const [filter, setFilter] = useState('all')
  const [newFolder, setNewFolder] = useState('')
  const [search, setSearch] = useState('')
  const needle = search.trim().toLowerCase()
  const visible = archive
    .filter(chat => filter === 'all' || (filter === 'unfiled' ? !chat.folder : chat.folder === filter))
    .filter(chat => !needle || chat.title.toLowerCase().includes(needle) || chat.turns.some(turn => turn.content.toLowerCase().includes(needle)))
  const addNamedFolder = event => {
    event.preventDefault()
    if (createFolder(newFolder)) setNewFolder('')
  }
  return <div className="ai-history" aria-label="Chat history">
    <div className="ai-history-top">
      <button type="button" className="secondary-button" onClick={() => setHistoryOpen(false)}><ChevronLeft size={15} /> Back to chat</button>
      <strong>Chat history</strong>
    </div>
    {error && <p className="ai-history-error" role="alert">{error}</p>}
    {unsaved && <p className="ai-history-unsaved" aria-live="polite">{AI_UNSAVED_NOTE}</p>}
    <input className="ai-history-search" type="search" value={search} onChange={event => setSearch(event.target.value)} placeholder="Search chats" aria-label="Search past chats" />
    <div className="ai-history-filing">
      <div className="ai-history-folders" role="group" aria-label="Folders">
        {[['all', 'All'], ['unfiled', 'Unfiled'], ...folders.map(folder => [folder, folder])].map(([value, label]) => (
          <span className="ai-history-chip" key={value}>
            <button type="button" className={filter === value ? 'is-active' : ''} aria-pressed={filter === value} onClick={() => setFilter(value)}>{label}</button>
            {!['all', 'unfiled'].includes(value) && <button type="button" className="ai-history-chip-remove" onClick={() => { deleteFolder(value); if (filter === value) setFilter('all') }} aria-label={`Delete folder ${label}`} title="Delete folder (its chats become Unfiled)"><X size={12} /></button>}
          </span>
        ))}
      </div>
      <form className="ai-history-new-folder" onSubmit={addNamedFolder}>
        <input value={newFolder} onChange={event => setNewFolder(event.target.value)} maxLength={40} placeholder="New folder" aria-label="New folder name" />
        <button type="submit" className="secondary-button" disabled={!newFolder.trim()}><Plus size={14} /> Add folder</button>
      </form>
    </div>
    {visible.length === 0
      ? <p className="ai-history-empty">{archive.length ? (needle ? 'No chats match that search.' : 'No chats in this folder.') : 'Your chats appear here as soon as you send a message.'}</p>
      : <ul className="ai-history-list">
        {visible.map(chat => {
          const isOpen = chat.id === chatId
          return <li key={chat.id} className={isOpen ? 'is-current' : undefined}>
            <button type="button" className="ai-history-open" onClick={() => openChat(chat.id)}>
              <strong>{chat.title}</strong>
              <small>{isOpen && <span className="ai-history-current-tag">Current</span>}{chat.updatedAt ? `${formatDateTime(chat.updatedAt)} · ` : ''}{chat.turns.length} {chat.turns.length === 1 ? 'message' : 'messages'}</small>
            </button>
            <select className="ai-history-select" value={isOpen ? currentFolder : chat.folder} onChange={event => moveChat(chat.id, event.target.value)} aria-label={isOpen ? "This chat's folder" : `Folder for ${chat.title}`}>
              <option value="">Unfiled</option>
              {folders.map(folder => <option key={folder} value={folder}>{folder}</option>)}
            </select>
            <button type="button" className="ai-history-delete" onClick={() => deleteChat(chat.id)} aria-label={`Delete chat ${chat.title}`} title="Delete chat"><Trash2 size={14} /></button>
          </li>
        })}
      </ul>}
  </div>
}

// The transcript, the action card and the composer, shared by the dock and the
// page. Only the dock has a heading of its own - the page wears the standard
// page header - so it arrives as a slot.
function AssistantChatBody({ conversation, transcriptRef, heading }) {
  const { turns, streaming, webSearch, setWebSearch, pendingActions, message, setMessage, error, busy, unsaved, attachment, setAttachment, attaching, documentNote, attachFile, pasteFile, ask, resolvePendingActions, clearConfirm, setClearConfirm, historyOpen, undoable, undoChanges, dismissUndo } = conversation
  // The box grows with the message, then scrolls; clearing it after a send shrinks it back.
  const composerRef = useRef(null)
  useLayoutEffect(() => { fitTextarea(composerRef.current) }, [message, historyOpen])
  if (historyOpen) {
    return <>
      {heading}
      <AssistantHistory conversation={conversation} />
      <ConfirmDialog state={clearConfirm} onClose={() => setClearConfirm(null)} />
    </>
  }
  return <>
    {heading}
    <div ref={transcriptRef} className="ai-chat-messages" role="log" aria-live="polite" aria-label="Zuri conversation">
      {!turns.length && !error && <div className="ai-chat-empty">
        <span className="ai-chat-empty-icon" aria-hidden="true"><Sparkles size={20} /></span>
        <strong>Start a conversation</strong>
        <span>Ask about work in this workspace or attach a file.</span>
        <div className="ai-chat-prompts" aria-label="Suggested questions">
          {AI_STARTER_PROMPTS.map(([label, Icon]) => <button type="button" key={label} onClick={() => setMessage(label)}><Icon size={14} /> {label}</button>)}
        </div>
      </div>}
      {turns.map((turn, index) => (
        <div className={`ai-chat-row is-${turn.role}`} key={`${turn.role}-${index}`}>
          <span className="ai-chat-avatar" aria-hidden="true">{turn.role === 'user' ? <UserRound size={13} /> : <Sparkles size={13} />}</span>
          <div className="ai-chat-turn">
            <span className="ai-chat-sender">{turn.role === 'user' ? 'You' : 'Zuri'}</span>
            {/* Zuri answers in markdown, and only what this app renders reaches
                the page: the converter escapes the model's text on the way in and
                the sanitiser validates what comes out. The reader's own turn is
                text as typed, so it stays a plain node. */}
            {turn.role === 'assistant'
              ? <div className="ai-chat-bubble is-rich" dangerouslySetInnerHTML={{ __html: cleanHtml(renderAssistantMarkdown(turn.content)) }} />
              : <div className="ai-chat-bubble">
                {turn.attachment && <SentAttachment attachment={turn.attachment} />}
                {turn.content}
              </div>}
            <CopyMessageButton turn={turn} />
          </div>
        </div>
      ))}
      {pendingActions.length > 0 && <PendingActionsCard actions={pendingActions} busy={busy} onDecide={resolvePendingActions} />}
      {undoable.length > 0 && !pendingActions.length && <UndoCard entries={undoable} busy={busy} onUndo={undoChanges} onDismiss={dismissUndo} />}
      {/* The growing reply is hidden from screen readers, which would otherwise
          reread it with every word; they hear the finished one as it is filed. */}
      {busy && streaming && <>
        <div className="ai-chat-row is-assistant" aria-hidden="true"><span className="ai-chat-avatar"><Sparkles size={13} /></span><div className="ai-chat-turn"><span className="ai-chat-sender">Zuri</span><div className="ai-chat-bubble is-rich is-arriving" dangerouslySetInnerHTML={{ __html: cleanHtml(renderAssistantMarkdown(streaming)) }} /></div></div>
        <span className="sr-only" role="status">Zuri is replying</span>
      </>}
      {busy && !streaming && <div className="ai-chat-row is-assistant"><span className="ai-chat-avatar" aria-hidden="true"><Sparkles size={13} /></span><div className="ai-chat-turn"><span className="ai-chat-sender">Zuri</span><div className="ai-chat-bubble is-thinking" role="status">Thinking...</div></div></div>}
      {documentNote && <div className="ai-chat-doc-note" role="status">{documentNote}</div>}
      {unsaved && <div className="ai-chat-doc-note" aria-live="polite">{AI_UNSAVED_NOTE}</div>}
      {error && <div role="alert" className="ai-chat-error">{error}</div>}
    </div>
    <form onSubmit={ask} className="ai-chat-composer is-stacked">
      {attachment && <div className="ai-chat-attachment">
        {isImageAttachment(attachment.name) && attachment.url
          ? <img className="ai-chat-attachment-thumb" src={attachment.url} alt="" />
          : <FileText size={15} />}
        <span title={attachment.name}>{attachment.name}</span>
        <button type="button" onClick={() => setAttachment(null)} aria-label={`Remove ${attachment.name}`}><X size={14} /></button>
      </div>}
      {/* Text is redacted before it leaves the workspace; a picture cannot be,
          so the reader is told which one they are about to send. */}
      {attachment && isImageAttachment(attachment.name) && (
        <p className="ai-chat-attach-notice">An image is sent to the AI provider as a picture, and is not redacted.</p>
      )}
      {attaching && <p className="ai-chat-attach-status" role="status">Attaching...</p>}
      {webSearch && <p className="ai-chat-attach-notice">Web search is on: each message is searched for through your AI provider.</p>}
      <div className="ai-chat-composer-row">
        <div className="ai-chat-input-shell">
          <textarea ref={composerRef} rows={1} value={message} onChange={event => setMessage(event.target.value)} onPaste={pasteFile} onKeyDown={event => { if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing && !busy) { event.preventDefault(); event.currentTarget.form.requestSubmit() } }} className="ai-chat-input" aria-label="Message to Zuri" placeholder={attachment ? 'Ask about the attached file...' : 'Ask anything...'} />
          <div className="ai-chat-toolbar">
            <label className="ai-chat-attach" title="Attach a document for Zuri to read">
              <Paperclip size={19} />
              <input type="file" onChange={attachFile} disabled={attaching || busy} accept=".pdf,.docx,.txt,.md,.csv,.json,.xml,.log,.yaml,.yml,.xlsx,.xlsm,.png,.jpg,.jpeg,.gif,.bmp,.tif,.tiff,.webp" aria-label="Attach a document for Zuri to read" />
            </label>
            <button type="button" className="ai-chat-web" aria-pressed={webSearch} onClick={() => setWebSearch(on => !on)} title={webSearch ? 'Web search is on' : 'Search the web'} aria-label="Web search"><Globe size={17} aria-hidden="true" /><span>Web</span></button>
            <button className="ai-chat-send" disabled={busy || (!message.trim() && !attachment)} aria-label="Send message"><Send size={20} /></button>
          </div>
        </div>
      </div>
    </form>
    <ConfirmDialog
      state={clearConfirm}
      onClose={() => setClearConfirm(null)}
    />
  </>
}

export function AssistantFlyout({ workspaceId, onClose, onMinimize, onExpand }) {
  const launcherRef = useRef(document.activeElement)
  const transcriptRef = useRef(null)
  const conversation = useAssistantConversation(workspaceId, transcriptRef)
  const { busy, canClear, clearConversation } = conversation
  // Non-modal still dismisses on any outside interaction, which closed the
  // assistant the moment anyone clicked a nav tab. A docked window is not a
  // popover: it stays put and leaves Escape and the close button as the ways out.
  return <Dialog open modal={false} onOpenChange={open => { if (!open) onClose() }}>
    <DialogContent position="dock" className="ai-chat-window" overlayClassName="ai-chat-overlay" showCloseButton={false} aria-describedby={undefined} onInteractOutside={event => event.preventDefault()} onCloseAutoFocus={event => { event.preventDefault(); if (launcherRef.current?.isConnected) launcherRef.current.focus() }}>
      <AssistantChatBody
        conversation={conversation}
        transcriptRef={transcriptRef}
        heading={<div className="ai-chat-heading">
          <div className="ai-chat-heading-copy">
            <span className="ai-chat-title-icon" aria-hidden="true"><Sparkles size={17} /></span>
            <div>
              <div className="ai-chat-title-row">
                <DialogTitle className="ai-chat-title">Zuri</DialogTitle>
                <span className="ai-chat-status"><span aria-hidden="true" /> Ready</span>
              </div>
              <p>Workspace assistant</p>
            </div>
          </div>
          <div className="ai-chat-actions">
            {/* Five actions used to sit in a row; they live in one menu now, and only Close
                stays on the bar. Every action is still here, with the same names. */}
            <button type="button" className="ai-chat-action-button" onClick={conversation.newChat} disabled={!conversation.canStartNew} aria-label="New chat" title="New chat - the current one stays in history"><Plus size={15} /></button>
            <DropdownMenu>
              <DropdownMenuTrigger asChild>
                <button type="button" className="ai-chat-action-button" aria-label="Zuri options" title="Zuri options"><MoreHorizontal size={14} /></button>
              </DropdownMenuTrigger>
              <DropdownMenuContent align="end" className="ai-chat-menu">
                <DropdownMenuItem onSelect={() => conversation.setHistoryOpen(open => !open)}><History size={14} /> <span>Chat history</span></DropdownMenuItem>
                <DropdownMenuItem disabled={!canClear} onSelect={clearConversation}><Trash2 size={14} /> <span>Clear conversation</span></DropdownMenuItem>
                {(onExpand || onMinimize) && <DropdownMenuSeparator />}
                {onExpand && <DropdownMenuItem onSelect={onExpand}><Maximize2 size={14} /> <span>Expand Zuri</span></DropdownMenuItem>}
                {onMinimize && <DropdownMenuItem onSelect={onMinimize}><Minus size={14} /> <span>Minimize Zuri</span></DropdownMenuItem>}
              </DropdownMenuContent>
            </DropdownMenu>
            <button type="button" className="ai-chat-action-button is-close" onClick={onClose} aria-label="Close Zuri" title="Close Zuri"><X size={14} /></button>
          </div>
        </div>}
      />
    </DialogContent>
  </Dialog>
}

// The same conversation on a page of its own, for work that needs more room than
// the dock gives: a long plan, a transcript worth reading back, a document to
// discuss beside its answer.
export function AssistantPage({ workspaceId }) {
  const transcriptRef = useRef(null)
  const conversation = useAssistantConversation(workspaceId, transcriptRef)
  return <section className="workspace-view ai-page">
    <div className="ai-page-column">
      <WorkspaceViewHeading
        eyebrow="Assistant"
        title="Zuri"
        subtitle="Ask about work in this workspace, or attach a file for Zuri to read."
        actions={<div className="ai-page-actions">
          <button type="button" className="secondary-button ai-page-icon-button" onClick={conversation.newChat} disabled={!conversation.canStartNew} aria-label="New chat" title="New chat - the current one stays in history"><Plus size={15} /></button>
          <button type="button" className="secondary-button ai-page-icon-button" onClick={() => conversation.setHistoryOpen(open => !open)} aria-label="Chat history" aria-pressed={conversation.historyOpen} title="Chat history"><History size={15} /></button>
          <button type="button" className="secondary-button ai-page-icon-button" onClick={conversation.clearConversation} disabled={!conversation.canClear} aria-label="Clear conversation" title="Clear conversation"><Trash2 size={15} /></button>
        </div>}
      />
      <AssistantChatBody conversation={conversation} transcriptRef={transcriptRef} />
    </div>
  </section>
}

// Who has used Zuri today and over the last week, for whoever manages access.
function AiUsageList({ workspaceId, reloadKey }) {
  const [usage, setUsage] = useState(null)
  useEffect(() => {
    let active = true
    fetch(`/api/workspaces/${workspaceId}/ai/usage/`, { credentials: 'include', headers: headers(workspaceId) })
      .then(response => (response.ok ? response.json() : null))
      .then(result => { if (active) setUsage(result) })
      .catch(() => {})
    return () => { active = false }
  }, [workspaceId, reloadKey])
  if (!usage) return null
  if (!usage.users.length) return <p className="ai-members-empty">No Zuri messages in the last 7 days.</p>
  return <table className="ai-usage-table">
    <caption className="visually-hidden">Zuri messages per person</caption>
    <thead><tr><th scope="col">Person</th><th scope="col">Today</th><th scope="col">7 days</th><th scope="col">Tokens (in / out)</th></tr></thead>
    <tbody>
      {usage.users.map(row => <tr key={row.user_id}>
        <th scope="row">{row.name}</th>
        <td>{row.today}</td>
        <td>{row.week}</td>
        <td>{row.prompt_tokens.toLocaleString()} / {row.completion_tokens.toLocaleString()}</td>
      </tr>)}
    </tbody>
  </table>
}

export function AISettingsPanel({ workspaceId, members = [], canManageMembers }) {
  const [data, setData] = useState(null)
  const [helpOpen, setHelpOpen] = useState(false)
  const [notice, setNotice] = useState('')
  const [loadError, setLoadError] = useState('')
  const [reloadKey, setReloadKey] = useState(0)
  const [saveError, setSaveError] = useState(null)
  const [saving, setSaving] = useState(false)
  const [expandedProvider, setExpandedProvider] = useState('')
  const [confirmRemoveProvider, setConfirmRemoveProvider] = useState('')
  const [providerFieldErrors, setProviderFieldErrors] = useState({})
  const providerKeyRefs = useRef({})

  useEffect(() => {
    let active = true
    setLoadError('')
    setData(null)
    fetch(`/api/workspaces/${workspaceId}/ai/settings/`, { credentials: 'include', headers: headers(workspaceId) })
      .then(async response => {
        const result = await readJsonResponse(response, 'AI settings could not be loaded.')
        if (!active) return
        if (!response.ok) {
          setLoadError(result.error || 'AI settings could not be loaded.')
          return
        }
        setData({ ...result, savedSettings: result.settings, savedProviderConfig: result.provider_config })
      })
      .catch(error => active && setLoadError(error.message || 'AI settings could not be loaded.'))
    return () => { active = false }
  }, [workspaceId, reloadKey])

  if (loadError) return <Card className="settings-panel ai-settings-panel">
    <header className="ai-settings-heading">
      <div>
        <h2>AI assistance</h2>
        <p>Configure the providers available to this workspace and control who can use the assistant.</p>
      </div>
    </header>
    <Alert
      className="ai-settings-state-alert"
      tone="danger"
      title="AI settings could not be loaded"
      action={<Button type="button" size="sm" variant="outline" onClick={() => setReloadKey(current => current + 1)}>Try again</Button>}
    >
      {loadError}
    </Alert>
  </Card>
  if (!data) return <Card className="settings-panel p-5"><SkeletonGroup className="drawer-skeleton" label="Loading AI settings"><Skeleton variant="heading" /><Skeleton variant="line" /><Skeleton variant="row" /><Skeleton variant="row" /></SkeletonGroup></Card>

  const settings = {
    ai_enabled: false,
    ai_user_ids: [],
    ai_enabled_providers: [],
    ai_default_provider: 'openai',
    ...(data.settings || {}),
  }
  settings.ai_user_ids = settings.ai_user_ids || []
  settings.ai_enabled_providers = settings.ai_enabled_providers || []
  const providerConfig = data.provider_config || {}
  const mayManage = Boolean(data.can_manage)
  const providerMeta = {
    openai: { label: 'OpenAI', description: 'Fast general model, best for summaries and drafting.' },
    claude: { label: 'Anthropic · Claude', description: 'Strong at long-context analysis and review.' },
    kimi: { label: 'Kimi', description: 'Long-context research for document-heavy work.' },
    deepseek: { label: 'DeepSeek', description: 'Efficient reasoning for technical workspace tasks.' },
  }

  const updateSettings = changes => {
    setNotice('')
    setSaveError(null)
    setData(current => ({
      ...current,
      settings: { ...(current.settings || {}), ...changes },
    }))
  }
  const updateProvider = (provider, changes) => {
    setNotice('')
    setSaveError(null)
    setProviderFieldErrors(current => {
      const next = { ...current }
      Object.keys(changes).forEach(field => { delete next[`${provider}.${field}`] })
      return next
    })
    setData(current => ({
      ...current,
      provider_config: {
        ...current.provider_config,
        [provider]: { ...(current.provider_config?.[provider] || {}), ...changes },
      },
    }))
  }
  const toggleProvider = provider => {
    const enabled = settings.ai_enabled_providers.includes(provider)
    updateSettings({ ai_enabled_providers: enabled
      ? settings.ai_enabled_providers.filter(value => value !== provider)
      : [...settings.ai_enabled_providers, provider] })
  }
  const toggleMember = id => updateSettings({ ai_user_ids: settings.ai_user_ids.includes(id)
    ? settings.ai_user_ids.filter(value => value !== id)
    : [...settings.ai_user_ids, id] })

  const updateMemberNote = (id, note) => updateSettings({ ai_member_notes: { ...settings.ai_member_notes, [id]: note } })

  const providerPayload = provider => {
    const config = providerConfig[provider] || {}
    return {
      base_url: config.base_url || '',
      model: config.model || '',
      api_key: config.api_key || '',
      clear_api_key: Boolean(config.clear_api_key),
    }
  }

  const validateProviderSettings = () => {
    const errors = {}
    AI_PROVIDERS.forEach(([provider, fallbackLabel]) => {
      const config = providerConfig[provider] || {}
      const label = providerMeta[provider]?.label || fallbackLabel
      const enabled = settings.ai_enabled_providers.includes(provider)
      const hasCredential = Boolean(config.has_api_key || String(config.api_key || '').trim())
      if (enabled && (!hasCredential || config.clear_api_key)) {
        errors[`${provider}.api_key`] = `Add and save an API key before enabling ${label}.`
      }
      const baseUrl = String(config.base_url || '').trim()
      if (baseUrl) {
        try {
          const parsed = new URL(baseUrl)
          if (parsed.protocol !== 'https:' || !parsed.hostname) {
            errors[`${provider}.base_url`] = `${label} base URL must be a valid HTTPS address.`
          }
        } catch {
          errors[`${provider}.base_url`] = `${label} base URL must be a valid HTTPS address.`
        }
      }
      const shouldResolveConnection = enabled || hasCredential || settings.ai_default_provider === provider
      if (shouldResolveConnection && !String(config.model || '').trim()) {
        errors[`${provider}.model`] = `Choose a model for ${label}.`
      }
    })
    return errors
  }

  const aiSaveFailure = (status, message, provider = '') => {
    if (status === 409) {
      return {
        tone: 'warning',
        title: 'Settings changed by another manager',
        message: 'Your unsaved edits are kept here. Reload the latest values before saving.',
        conflict: true,
      }
    }
    if (status === 403) {
      return {
        tone: 'warning',
        title: 'AI settings are read-only',
        message: message || 'Your role does not allow changing these Zuri settings.',
        retryable: false,
      }
    }
    if (status === 400) {
      return {
        tone: 'danger',
        title: 'AI settings need attention',
        message: message || 'Review the highlighted provider fields and try again.',
        provider,
        retryable: false,
      }
    }
    return {
      tone: 'danger',
      title: 'Could not save AI settings',
      message: message || 'Previous values are still active. Retry after checking the connection.',
      retryable: status === 0 || status === 429 || status >= 500,
    }
  }

  const providerFromMessage = message => {
    const lower = String(message || '').toLowerCase()
    return AI_PROVIDERS.find(([provider, label]) => lower.includes(provider) || lower.includes(label.toLowerCase()))?.[0] || ''
  }

  const cancel = () => {
    setData(current => ({
      ...current,
      settings: current.savedSettings || current.settings,
      provider_config: current.savedProviderConfig || current.provider_config,
    }))
    setExpandedProvider('')
    setConfirmRemoveProvider('')
    setProviderFieldErrors({})
    setSaveError(null)
    setNotice('')
  }

  const save = async () => {
    const validationErrors = validateProviderSettings()
    setProviderFieldErrors(validationErrors)
    setSaveError(null)
    if (Object.keys(validationErrors).length) {
      const [firstField] = Object.keys(validationErrors)
      const provider = firstField.split('.')[0]
      const field = firstField.split('.').slice(1).join('.')
      setExpandedProvider(provider)
      window.setTimeout(() => {
        document.getElementById(`ai-provider-${provider}-${field}`)?.focus()
      }, 0)
      return
    }
    setSaving(true)
    setNotice('')
    try {
      const response = await fetch(`/api/workspaces/${workspaceId}/ai/settings/`, {
        method: 'PATCH',
        credentials: 'include',
        headers: await csrf({ ...headers(workspaceId), 'Content-Type': 'application/json' }),
        body: JSON.stringify({
          ...settings,
          provider_config: Object.fromEntries(
            AI_PROVIDERS.map(([provider]) => [provider, providerPayload(provider)]),
          ),
        }),
      })
      const result = await readJsonResponse(response, 'Could not save AI settings.')
      if (!response.ok) {
        const provider = providerFromMessage(result.error)
        if (response.status === 400 && provider) {
          const message = result.error || ''
          const field = /base url/i.test(message) ? 'base_url' : /model/i.test(message) ? 'model' : 'api_key'
          setProviderFieldErrors({ [`${provider}.${field}`]: message })
          setExpandedProvider(provider)
        }
        const failure = aiSaveFailure(response.status, result.error, provider)
        if (failure.retryable) {
          setData(current => ({
            ...current,
            settings: current.savedSettings || current.settings,
            provider_config: current.savedProviderConfig || current.provider_config,
          }))
        }
        setSaveError(failure)
        return
      }
      setData(current => ({
        ...current,
        ...result,
        savedSettings: result.settings,
        savedProviderConfig: result.provider_config,
      }))
      toast.success('Zuri access settings saved.')
    } catch (error) {
      const failure = aiSaveFailure(0, error.message || 'Could not save AI settings.')
      setData(current => ({
        ...current,
        settings: current.savedSettings || current.settings,
        provider_config: current.savedProviderConfig || current.provider_config,
      }))
      setSaveError(failure)
      setNotice(failure.message)
      toast.error(failure.message)
    } finally {
      setSaving(false)
    }
  }

  const beginKeyRotation = provider => {
    setExpandedProvider(provider)
    setConfirmRemoveProvider('')
    window.setTimeout(() => providerKeyRefs.current[provider]?.focus(), 0)
  }

  const removeProviderKey = provider => {
    const nextEnabledProviders = settings.ai_enabled_providers.filter(value => value !== provider)
    const fallbackDefault = nextEnabledProviders.find(value => providerConfig[value]?.has_api_key)
      || AI_PROVIDERS.map(([value]) => value).find(value => value !== provider && providerConfig[value]?.has_api_key)
      || settings.ai_default_provider
    updateProvider(provider, { api_key: '', clear_api_key: true })
    updateSettings({
      ai_enabled_providers: nextEnabledProviders,
      ...(settings.ai_default_provider === provider && fallbackDefault !== provider
        ? { ai_default_provider: fallbackDefault }
        : {}),
    })
    setConfirmRemoveProvider('')
  }

  const reloadLatest = () => {
    setSaveError(null)
    setProviderFieldErrors({})
    setReloadKey(current => current + 1)
  }

  return <Card className="settings-panel ai-settings-panel">
    <header className="ai-settings-heading">
      <div>
        <h2>AI assistance</h2>
        <p>Configure the providers available to this workspace and control who can use the assistant. Provider keys are stored encrypted and never exposed to members.</p>
      </div>
      <button
        type="button"
        className="ai-settings-help-toggle"
        aria-expanded={helpOpen}
        aria-label="Setup help"
        title="Setup help"
        onClick={() => setHelpOpen(current => !current)}
      >
        <HelpCircle size={17} />
      </button>
    </header>

    {helpOpen && <div className="ai-settings-help">
      <strong>Connect a provider</strong>
      <p>Create an API key in the provider's developer console, add it to the provider row, choose the model, then save. Default base URLs are already filled in for a compatible gateway or proxy.</p>
      <p>Railway environment variables still work as a fallback, but they are not required for workspace setup.</p>
    </div>}

    <div className="ai-settings-enable-row">
      <div>
        <strong>Enable AI assistance</strong>
        <span>Turns on the workspace assistant, AI summaries and provider-backed features.</span>
      </div>
      <button
        type="button"
        role="switch"
        className="ai-settings-switch"
        aria-label="Enable AI assistance"
        aria-checked={settings.ai_enabled}
        disabled={!mayManage}
        onClick={() => updateSettings({ ai_enabled: !settings.ai_enabled })}
      >
        <span aria-hidden="true" />
      </button>
    </div>

    <section className="ai-settings-providers" aria-labelledby="ai-provider-heading">
      <h3 id="ai-provider-heading">Default provider</h3>
      <div className="ai-provider-list">
        {AI_PROVIDERS.map(([provider, fallbackLabel]) => {
          const config = providerConfig[provider] || {}
          const meta = providerMeta[provider] || { label: fallbackLabel, description: 'Provider-backed assistant capabilities.' }
          const enabled = settings.ai_enabled_providers.includes(provider)
          const isDefault = settings.ai_default_provider === provider
          const isExpanded = expandedProvider === provider
          const status = config.clear_api_key
            ? { label: 'Removal pending', className: 'is-disabled' }
            : !config.has_api_key && !config.api_key
              ? { label: 'Not connected', className: 'is-offline' }
              : isDefault
                ? { label: 'Default', className: 'is-default' }
              : (config.has_api_key || config.api_key) && enabled
                ? { label: 'Ready', className: 'is-ready' }
                : config.has_api_key || config.api_key
                  ? { label: 'Disabled', className: 'is-disabled' }
                  : { label: 'Not connected', className: 'is-offline' }

          return <div className="ai-provider-block" key={provider}>
            <div className={`ai-provider-row ${isDefault ? 'is-selected' : ''}`}>
              <button
                type="button"
                className="ai-provider-radio"
                aria-label={`Use ${meta.label} as the default provider`}
                aria-pressed={isDefault}
                disabled={!mayManage || (!config.has_api_key && !config.api_key) || config.clear_api_key}
                onClick={() => updateSettings({ ai_default_provider: provider })}
              >
                <span aria-hidden="true" />
              </button>
              <button
                type="button"
                className="ai-provider-summary"
                aria-expanded={isExpanded}
                aria-controls={`ai-provider-config-${provider}`}
                onClick={() => setExpandedProvider(current => current === provider ? '' : provider)}
              >
                <strong>{meta.label}{config.model ? ` · ${config.model}` : ''}</strong>
                <span>{meta.description}</span>
              </button>
              <button
                type="button"
                className={`ai-provider-status ${status.className}`}
                aria-expanded={isExpanded}
                aria-controls={`ai-provider-config-${provider}`}
                aria-label={`Configure ${meta.label}; ${status.label}`}
                onClick={() => setExpandedProvider(current => current === provider ? '' : provider)}
              >
                {status.label}
              </button>
              {mayManage && config.has_api_key && !config.clear_api_key && (
                <button
                  type="button"
                  className="ai-provider-rotate"
                  onClick={() => beginKeyRotation(provider)}
                >
                  Rotate key
                </button>
              )}
            </div>
            {isExpanded && <div className="ai-provider-config" id={`ai-provider-config-${provider}`}>
              <div className="ai-provider-config-grid">
                <label className="ai-provider-config-key">API key
                  <input
                    id={`ai-provider-${provider}-api_key`}
                    ref={node => { providerKeyRefs.current[provider] = node }}
                    type="password"
                    value={config.api_key || ''}
                    onChange={event => {
                      setConfirmRemoveProvider('')
                      updateProvider(provider, { api_key: event.target.value, clear_api_key: false })
                    }}
                    placeholder={config.has_api_key ? `Enter a new key to replace ${config.key_hint}` : `Paste your ${meta.label} API key`}
                    autoComplete="new-password"
                    disabled={!mayManage}
                    aria-invalid={Boolean(providerFieldErrors[`${provider}.api_key`])}
                    aria-describedby={providerFieldErrors[`${provider}.api_key`] ? `ai-provider-${provider}-api-key-error` : undefined}
                  />
                  {config.api_key && config.has_api_key && (
                    <small className="ai-provider-credential-state">New key ready to replace {config.key_hint}.</small>
                  )}
                  {providerFieldErrors[`${provider}.api_key`] && (
                    <small id={`ai-provider-${provider}-api-key-error`} className="settings-field-error">
                      {providerFieldErrors[`${provider}.api_key`]}
                    </small>
                  )}
                </label>
                <label>Base URL
                  <input
                    id={`ai-provider-${provider}-base_url`}
                    type="url"
                    value={config.base_url || ''}
                    onChange={event => updateProvider(provider, { base_url: event.target.value })}
                    disabled={!mayManage}
                    aria-invalid={Boolean(providerFieldErrors[`${provider}.base_url`])}
                    aria-describedby={providerFieldErrors[`${provider}.base_url`] ? `ai-provider-${provider}-base-url-error` : undefined}
                  />
                  {providerFieldErrors[`${provider}.base_url`] && (
                    <small id={`ai-provider-${provider}-base-url-error`} className="settings-field-error">
                      {providerFieldErrors[`${provider}.base_url`]}
                    </small>
                  )}
                </label>
                <label>Model
                  <input
                    id={`ai-provider-${provider}-model`}
                    value={config.model || ''}
                    onChange={event => updateProvider(provider, { model: event.target.value })}
                    disabled={!mayManage}
                    aria-invalid={Boolean(providerFieldErrors[`${provider}.model`])}
                    aria-describedby={providerFieldErrors[`${provider}.model`] ? `ai-provider-${provider}-model-error` : undefined}
                  />
                  {providerFieldErrors[`${provider}.model`] && (
                    <small id={`ai-provider-${provider}-model-error`} className="settings-field-error">
                      {providerFieldErrors[`${provider}.model`]}
                    </small>
                  )}
                </label>
              </div>
              <div className="ai-provider-config-actions">
                <label className="ai-provider-enabled">
                  <input
                    type="checkbox"
                    checked={enabled}
                    onChange={() => toggleProvider(provider)}
                    disabled={!mayManage || (!config.has_api_key && !config.api_key) || config.clear_api_key}
                  />
                  <span>Provider enabled</span>
                </label>
                {mayManage && (config.has_api_key || config.clear_api_key) && (
                  <button
                    type="button"
                    className="ai-provider-remove-key"
                    onClick={() => {
                      if (config.clear_api_key) {
                        updateProvider(provider, { clear_api_key: false })
                        return
                      }
                      setConfirmRemoveProvider(current => current === provider ? '' : provider)
                    }}
                  >
                    {config.clear_api_key ? 'Keep saved key' : 'Remove saved key'}
                  </button>
                )}
              </div>
              {confirmRemoveProvider === provider && !config.clear_api_key && (
                <div className="ai-provider-remove-confirm" role="alert">
                  <div>
                    <strong>Remove saved provider key?</strong>
                    <p>Zuri falls back to no provider until another key is saved.</p>
                  </div>
                  <div>
                    <Button type="button" size="sm" variant="outline" onClick={() => setConfirmRemoveProvider('')}>Cancel</Button>
                    <Button type="button" size="sm" variant="destructive" onClick={() => removeProviderKey(provider)}>Remove</Button>
                  </div>
                </div>
              )}
              {config.clear_api_key && <p className="ai-provider-pending">The saved key will be removed when you save.</p>}
            </div>}
          </div>
        })}
      </div>
    </section>

    <section className="ai-settings-usage" aria-labelledby="ai-usage-heading">
      <div className="ai-settings-members-heading">
        <h3 id="ai-usage-heading">Usage and limits</h3>
        <p>Cap how many messages each person can send Zuri in a day. Owners are never held to it.</p>
      </div>
      <label className="ai-usage-limit">
        <span>Daily messages per person (0 for no limit)</span>
        <input
          type="number"
          min="0"
          max="10000"
          inputMode="numeric"
          value={settings.ai_daily_limit ?? 0}
          disabled={!mayManage}
          onChange={event => updateSettings({ ai_daily_limit: Math.max(0, Math.min(10000, parseInt(event.target.value, 10) || 0)) })}
          aria-label="Daily Zuri messages per person"
        />
      </label>
      {mayManage && <AiUsageList workspaceId={workspaceId} reloadKey={reloadKey} />}
    </section>

    <section className="ai-settings-members" aria-labelledby="ai-members-heading">
      <div className="ai-settings-members-heading">
        <h3 id="ai-members-heading">Members allowed to use AI</h3>
        <p>Owners and managers always have access. Select the other team members who may use the company key.</p>
      </div>
      <div className="ai-member-list">
        {members.length ? members.map(member => {
          const name = [member.first_name, member.last_name].filter(Boolean).join(' ') || member.email
          const allowed = settings.ai_user_ids.includes(member.id)
          return <div className="ai-member-row" key={member.id}>
            <Avatar name={name} avatarUrl={member.avatar_url} presence={member.presence} className="ai-member-avatar" />
            <span className="ai-member-copy">
              <strong>{name}</strong>
              {member.email && member.email !== name && <small>{member.email}</small>}
            </span>
            <button
              type="button"
              role="switch"
              className="ai-settings-switch is-small"
              aria-label={`Allow ${name} to use AI`}
              aria-checked={allowed}
              disabled={!mayManage}
              onClick={() => toggleMember(member.id)}
            >
              <span aria-hidden="true" />
            </button>
          </div>
        }) : <p className="ai-members-empty">No workspace members are available.</p>}
      </div>
    </section>

    {settings.ai_member_notes && <section className="ai-settings-members" aria-labelledby="ai-notes-heading">
      <div className="ai-settings-members-heading">
        <h3 id="ai-notes-heading">What each person handles</h3>
        <p>A few words for each person, such as "publicity and content". Zuri uses them to suggest who should take work. They are sent to the AI provider with names hidden.</p>
      </div>
      <div className="ai-member-list">
        {members.map(member => {
          const name = [member.first_name, member.last_name].filter(Boolean).join(' ') || member.email
          return <label className="ai-member-note" key={member.id}>
            <span>{name}</span>
            <input type="text" maxLength={200} value={settings.ai_member_notes[member.id] || ''} onChange={event => updateMemberNote(member.id, event.target.value)} placeholder="What they are responsible for" aria-label={`What ${name} handles`} />
          </label>
        })}
      </div>
    </section>}

    {saveError && <Alert
      className="ai-settings-state-alert"
      tone={saveError.tone}
      title={saveError.title}
      action={saveError.conflict ? (
        <div className="ai-settings-alert-actions">
          <Button type="button" size="sm" variant="outline" onClick={reloadLatest}>Reload latest</Button>
          <Button type="button" size="sm" variant="outline" onClick={() => setSaveError(null)}>Review edits</Button>
        </div>
      ) : saveError.retryable ? (
        <Button type="button" size="sm" variant="outline" onClick={save}>Try again</Button>
      ) : null}
    >
      {saveError.message}
    </Alert>}

    {mayManage && <footer className="ai-settings-footer">
      <button type="button" className="ai-settings-cancel" onClick={cancel} disabled={saving}>Cancel</button>
      <button type="button" className="ai-settings-save" onClick={save} disabled={saving}>
        {saving ? <><Save size={15} /> Saving…</> : 'Save'}
      </button>
    </footer>}
    {notice && !saveError && <p className="workspace-inline-status ai-settings-notice" role="status">{notice}</p>}
  </Card>
}
