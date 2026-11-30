import { render, screen } from '@testing-library/react'

import { taskMatchesScope, default as WorkScopeSelector } from './WorkScopeSelector.jsx'

describe('taskMatchesScope', () => {
  it('returns true for all scope', () => {
    expect(taskMatchesScope({ id: 1 }, 'all')).toBe(true)
    expect(taskMatchesScope({ id: 2, project_id: 5 }, 'all')).toBe(true)
    expect(taskMatchesScope({ id: 3, project_id: null }, 'all')).toBe(true)
  })

  it('returns true for operations scope when no project_id', () => {
    expect(taskMatchesScope({ id: 1 }, 'operations')).toBe(true)
    expect(taskMatchesScope({ id: 2, project_id: null }, 'operations')).toBe(true)
    expect(taskMatchesScope({ id: 3, project_id: undefined }, 'operations')).toBe(true)
  })

  it('returns false for operations scope when project_id exists', () => {
    expect(taskMatchesScope({ id: 1, project_id: 5 }, 'operations')).toBe(false)
  })

  it('returns true when project_id matches scope', () => {
    expect(taskMatchesScope({ id: 1, project_id: 5 }, '5')).toBe(true)
    expect(taskMatchesScope({ id: 2, project_id: '7' }, 7)).toBe(true)
    expect(taskMatchesScope({ id: 3, project_id: '10' }, '10')).toBe(true)
  })

  it('returns false when project_id does not match scope', () => {
    expect(taskMatchesScope({ id: 1, project_id: 5 }, '8')).toBe(false)
    expect(taskMatchesScope({ id: 2, project_id: '3' }, '7')).toBe(false)
  })
})

describe('WorkScopeSelector', () => {
  const projects = [
    { id: 1, name: 'Website' },
    { id: 2, name: 'Mobile App' },
    { id: 3, name: 'API' }
  ]

  it('renders with default props', () => {
    render(<WorkScopeSelector />)
    expect(screen.getByText('Work scope')).toBeInTheDocument()
    const select = screen.getByRole('combobox')
    expect(select).toHaveTextContent('All work')
  })

  it('renders compact variant', () => {
    render(<WorkScopeSelector compact />)
    expect(screen.getByText('Work scope')).toBeInTheDocument()
  })

  it('renders custom label', () => {
    render(<WorkScopeSelector label="Filter by" />)
    expect(screen.getByText('Filter by')).toBeInTheDocument()
  })

  it('shows selected project name when a project is selected', () => {
    render(<WorkScopeSelector value="2" projects={projects} />)
    expect(screen.getByText('Project: Mobile App')).toBeInTheDocument()
  })

  it('shows All work when operations is selected', () => {
    render(<WorkScopeSelector value="operations" projects={projects} />)
    expect(screen.getByText('Ongoing work not linked to a project')).toBeInTheDocument()
  })

  it('shows All work and every project when no scope selected', () => {
    render(<WorkScopeSelector value="all" projects={projects} />)
    expect(screen.getByText('Operations and every project')).toBeInTheDocument()
  })






})
