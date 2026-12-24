import {useLayoutEffect,useRef,type ReactNode} from 'react'

export function Drawer({side, close, label, children}: {side: 'left'|'right'; label?:string; close: () => void; children: ReactNode}) {
  const dialog = useRef<HTMLDialogElement>(null)
  useLayoutEffect(() => {
    const el = dialog.current!
    el.showModal()
    el.querySelector<HTMLElement>('.verdict, .history-detail, .setup, [data-back]')?.focus()
    return () => el.close()
  }, [])
  return <dialog ref={dialog} className={'drawer '+side} aria-label={label??(side === 'left' ? '算例与运行历史' : '检查器')}
    onCancel={e => {e.preventDefault(); close()}} onClick={e => {if (e.target === e.currentTarget) close()}}>
    {children}
  </dialog>
}
