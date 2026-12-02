export type SentUpdate =
    { day: "same" | "previous"; clock: string } | { day: "none" };

export function sentUpdate(
    send: string,
    updates: readonly string[],
): SentUpdate {
    const latestFirst = [...updates].sort().reverse();
    const sameDay = latestFirst.find((clock) => clock <= send);
    if (sameDay !== undefined) return { day: "same", clock: sameDay };
    const [latest] = latestFirst;
    return latest === undefined
        ? { day: "none" }
        : { day: "previous", clock: latest };
}
