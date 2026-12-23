import {useEffect, useRef, useState} from 'react'
import {call} from '../bridge'
import {defaults, type Case, type Input, type Session} from '../data'
import type {Preview} from '../Plan'
import {request, type Form} from './SetupInspector'

const strings = (values: object) => Object.fromEntries(Object.entries(values).map(([k,v]) => [k, String(v)]))

export function useDraft(session: Session | undefined, onEdit: () => void) {
  const [preset, setPreset] = useState(2)
  const [form, setForm] = useState<Form>({})
  const [snapshot, setSnapshot] = useState<{grid: Preview; input: Input}>()
  const [gridError, setGridError] = useState('')
  const manualGrid = useRef(false)
  const revision = useRef(0)
  const [pending, setPending] = useState<{form: Form; autoGrid: boolean}>()
  const c = session?.cases[preset]

  function invalidate() {
    revision.current++
    setSnapshot(undefined)
    setGridError('')
  }
  function preview(next: Form, autoGrid: boolean) {
    invalidate()
    setPending({form: next, autoGrid})
  }
  function change(key: string, value: string) {
    setForm(prev => ({...prev, [key]: value}))
    onEdit()
    if (['ta','tb','ua','ub'].includes(key)) return
    if (['nx','ny','nz'].includes(key)) manualGrid.current = true
    preview({...form, [key]: value}, !manualGrid.current)
  }
  function reset(s: Session, i: number) {
    const next = strings(defaults(s.cases[i]))
    manualGrid.current = false
    setPreset(i)
    setForm(next)
    preview(next, false)
  }
  useEffect(() => {
    if (!c || !pending) return
    const id = revision.current
    const {ta,tb,ua,ub} = defaults(c)
    const {form, autoGrid} = pending
    const timer = setTimeout(async () => {
      try {
        const input = request(preset, {...form, ...strings({ta,tb,ua,ub})})
        const {grid, solver} = await call<{grid: Preview; solver: Case['solver']}>('preview', {input, autoGrid})
        if (id !== revision.current) return
        if (grid.format !== 'tm1.grid-preview/0') throw Error('网格预览协议不匹配')
        const counts = {nx: solver.Nx, ny: solver.Ny, nz: solver.Nz}
        if (autoGrid && grid.axes && !grid.errors.length) setForm(prev => ({...prev, ...strings(counts)}))
        setSnapshot({grid, input: {...input, ...counts}})
      } catch (e) {
        if (id === revision.current) setGridError(String(e))
      }
    }, 180)
    return () => clearTimeout(timer)
  }, [c, preset, pending])

  return {preset, form, c, snapshot, gridError, reset, change, invalidate}
}
