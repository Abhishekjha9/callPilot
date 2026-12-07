"use client";

export function EditorMode({ advanced, onChange }: { advanced: boolean; onChange: (value: boolean) => void }) {
  return <div className="record-actions" role="group" aria-label="Editing mode">
    <button type="button" className={advanced ? "secondary" : "primary"} aria-pressed={!advanced}
      onClick={() => onChange(false)}>Simple Mode</button>
    <button type="button" className={advanced ? "primary" : "secondary"} aria-pressed={advanced}
      onClick={() => onChange(true)}>Advanced Mode</button>
  </div>;
}
