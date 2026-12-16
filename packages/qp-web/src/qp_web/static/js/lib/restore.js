// Browser-driven serial restore of the last-run list: one confirmation, N request keys, strictly one start at a time,
// stop at the first non-success. A page reload never resumes the sequence.

export const ROW_STATES = Object.freeze(['PENDING', 'SENDING', 'WAITING', 'SUCCEEDED', 'FAILED', 'SKIPPED']);

export async function runSerialRestore(rows, { start, waitOperation, onUpdate = () => {}, shouldStop = () => false }) {
  const out = rows.map((r) => ({ ...r, state: 'PENDING', reason: null }));
  const emit = () => onUpdate(out.map((r) => ({ ...r })));
  emit();
  for (let i = 0; i < out.length; i += 1) {
    if (shouldStop()) {
      for (let j = i; j < out.length; j += 1) out[j].state = 'SKIPPED';
      emit();
      return out;
    }
    out[i].state = 'SENDING';
    emit();
    let accepted;
    try {
      accepted = await start(out[i]);
    } catch (err) {
      accepted = { ok: false, reason: String(err?.message ?? err) };
    }
    if (!accepted.ok) {
      out[i].state = 'FAILED';
      out[i].reason = accepted.reason ?? 'REJECTED';
      for (let j = i + 1; j < out.length; j += 1) out[j].state = 'SKIPPED';
      emit();
      return out;
    }
    out[i].state = 'WAITING';
    out[i].operation_id = accepted.operation_id;
    emit();
    const final = await waitOperation(accepted.operation_id);
    if (final !== 'SUCCEEDED') {
      out[i].state = 'FAILED';
      out[i].reason = final;
      for (let j = i + 1; j < out.length; j += 1) out[j].state = 'SKIPPED';
      emit();
      return out;
    }
    out[i].state = 'SUCCEEDED';
    emit();
  }
  return out;
}

/** Candidates: last_run.boot_seq == current boot_seq - 1 and active generation unchanged (BigInt compare). */
export function lastRunCandidates(catalogItems, bootSeq) {
  if (bootSeq === null || bootSeq === undefined) return { candidates: [], excluded: [] };
  const prev = (BigInt(bootSeq) - 1n).toString();
  const candidates = [];
  const excluded = [];
  for (const s of catalogItems) {
    if (!s.last_run || s.last_run.boot_seq !== prev) continue;
    if (s.active_generation === null) excluded.push({ ...s, why: '已无激活代次' });
    else if (s.active_generation !== s.last_run.generation) excluded.push({ ...s, why: `激活代次已变为 #${s.active_generation}` });
    else candidates.push(s);
  }
  return { candidates, excluded };
}
