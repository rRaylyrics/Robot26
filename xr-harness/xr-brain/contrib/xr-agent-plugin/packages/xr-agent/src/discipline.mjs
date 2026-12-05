/** Cooldown and consecutive-failure tracking shared by all write tools. */
export class WriteDiscipline {
    cooldownThreshold;
    now;
    consecutiveWriteFailures = 0;
    cooledDownUntil = 0;
    constructor(cooldownThreshold, now = () => Date.now()) {
        this.cooldownThreshold = cooldownThreshold;
        this.now = now;
    }
    /**
     * Whether a write may dispatch now.
     * @returns undefined when allowed; the reason string when refused.
     */
    writeRefusal() {
        if (this.cooledDownUntil !== 0 && this.now() < this.cooledDownUntil) {
            return `write cooldown: consecutive write failures reached ${this.cooldownThreshold}; writes resume after a read or a manual reset`;
        }
        return undefined;
    }
    /** Record one write outcome; safety tools and reads reset the failure streak. */
    record(kind, success) {
        if (kind === 'safety' || kind === 'read') {
            this.consecutiveWriteFailures = 0;
            this.cooledDownUntil = 0;
            return;
        }
        if (success) {
            this.consecutiveWriteFailures = 0;
            return;
        }
        this.consecutiveWriteFailures += 1;
        if (this.consecutiveWriteFailures >= this.cooldownThreshold) {
            // Back off for 10× the threshold in ms; a manual safety stop resets it.
            this.cooledDownUntil = this.now() + this.cooldownThreshold * 10_000;
        }
    }
}
