import { ExternalLink } from 'lucide-react';

export function normalizeDoi(value?: string | null): string {
  const doi = value?.trim().replace(/^(?:doi:\s*|https?:\/\/(?:dx\.)?doi\.org\/)/i, '').trim() ?? '';
  try { return decodeURIComponent(doi); } catch { return doi; }
}

export function DoiLink({ doi }: { doi?: string | null }) {
  const value = normalizeDoi(doi);
  if (!/^10\.\d{4,9}\/\S+$/.test(value)) return value ? <span>{value}</span> : null;
  const path = encodeURIComponent(value).replace(/%2F/g, '/');
  return (
    <a href={`https://doi.org/${path}`} target="_blank" rel="noopener noreferrer"
      className="inline-flex max-w-full items-center gap-1 break-all text-indigo-700 underline underline-offset-2 hover:text-indigo-900">
      <ExternalLink aria-hidden="true" className="h-3 w-3 shrink-0" />
      <span>{value}</span>
    </a>
  );
}
