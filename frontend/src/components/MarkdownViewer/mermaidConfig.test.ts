import { describe, it, expect } from 'vitest'
import mermaid from 'mermaid'
import './MarkdownViewer'

// Uses the real mermaid (MarkdownViewer.test.tsx mocks it), so these tests also fail if a
// mermaid upgrade changes how its defaults combine with the options we pass (#585).
// Mermaid applies the options for a diagram's own type only while it handles that diagram,
// so the config is read while the parse is still pending.
async function resolvedConfig(code: string) {
  const parsed = mermaid.mermaidAPI.parse(code)
  const config = mermaid.mermaidAPI.getConfig()
  await parsed
  return config
}

describe('mermaid configuration', () => {
  it.each([
    ['flowchart', 'graph TD\n  A --> B'],
    ['state', 'stateDiagram-v2\n  [*] --> Idle'],
    ['class', 'classDiagram\n  class A'],
    ['er', 'erDiagram\n  A ||--o{ B : has'],
    ['sequence', 'sequenceDiagram\n  A->>B: hi'],
  ])('keeps the dagre layout and classic look for %s diagrams', async (_type, code) => {
    const config = await resolvedConfig(code)
    expect(config.layout).toBe('dagre')
    expect(config.look).toBe('classic')
  })

  it.each([
    ['mindmap', 'mindmap\n  root\n    A', 'cose-bilkent'],
    ['swimlane', 'swimlane-beta LR\n  subgraph A\n    a1 --> a2\n  end', 'swimlane'],
  ])('keeps the dedicated layout of %s diagrams', async (_type, code, layout) => {
    const config = await resolvedConfig(code)
    expect(config.layout).toBe(layout)
    expect(config.look).toBe('classic')
  })

  it('keeps the mermaid 11 node widths', async () => {
    const config = await resolvedConfig('graph TD\n  A --> B')
    expect(config.flowchart).toMatchObject({ wrappingWidth: 200, minNodeWidth: 0 })
    expect(config.state).toMatchObject({ wrappingWidth: 200, minNodeWidth: 0 })
  })

  it('applies the theme and layout set by a directive', async () => {
    const config = await resolvedConfig(
      '%%{init: {"theme": "dark"}}%%\n%%{init: {"layout": "elk"}}%%\ngraph TD\n  A --> B'
    )
    expect(config.theme).toBe('dark')
    expect(config.layout).toBe('elk')
  })
})
