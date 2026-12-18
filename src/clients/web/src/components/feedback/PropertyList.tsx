import type { ReactNode } from 'react';

export default function PropertyList({ entries }: { entries: [string, ReactNode][] }) {
  return <dl className="property-list">{entries.map(([label, value]) =>
    value == null ? null : <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}</dl>;
}
