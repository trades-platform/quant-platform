// qp-web keeps at most one inspector connection to qp-data and answers 503 E_VIEW_PENDING to a second concurrent
// request. Every request of this tab that uses that connection (cached-bar view and inspection reads) therefore runs
// strictly one after another through this queue.

let tail: Promise<unknown> = Promise.resolve();

export function inspectorSerial<T>(task: () => Promise<T>): Promise<T> {
  const run = tail.then(task, task);
  tail = run.catch(() => undefined);
  return run;
}
