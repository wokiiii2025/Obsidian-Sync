import { App, Modal, Notice, Setting } from "obsidian";
import { computeLineDiff } from "./merge";

export interface ConflictDiffModalOptions {
  title: string;
  originalPath: string;
  conflictPath: string;
  localText: string;
  remoteText: string;
  keepLocalLabel: string;
  useRemoteLabel: string;
  closeLabel: string;
  onKeepLocal: () => Promise<void>;
  onUseRemote: () => Promise<void>;
}

export class ConflictDiffModal extends Modal {
  constructor(app: App, private readonly opts: ConflictDiffModalOptions) {
    super(app);
  }

  onOpen(): void {
    const { contentEl } = this;
    contentEl.empty();
    contentEl.addClass("zk-sync-diff-modal");

    contentEl.createEl("h2", { text: this.opts.title });
    contentEl.createEl("div", {
      cls: "zk-sync-diff-meta",
      text: `${this.opts.originalPath}  vs  ${this.opts.conflictPath}`
    });

    const diffLines = computeLineDiff(this.opts.localText, this.opts.remoteText);
    const diffContainer = contentEl.createDiv({ cls: "zk-sync-diff-body" });
    const limit = 800;
    for (const line of diffLines.slice(0, limit)) {
      const prefix = line.type === "add" ? "+ " : line.type === "del" ? "- " : "  ";
      diffContainer.createDiv({
        cls: `zk-sync-diff-line is-${line.type}`,
        text: `${prefix}${line.text}`
      });
    }
    if (diffLines.length > limit) {
      diffContainer.createDiv({
        cls: "zk-sync-diff-line is-equal",
        text: `... (${diffLines.length - limit} more lines omitted)`
      });
    }

    new Setting(contentEl)
      .addButton((btn) =>
        btn.setButtonText(this.opts.closeLabel).onClick(() => {
          this.close();
        })
      )
      .addButton((btn) =>
        btn.setButtonText(this.opts.keepLocalLabel).onClick(async () => {
          btn.setDisabled(true);
          await this.opts.onKeepLocal();
          this.close();
        })
      )
      .addButton((btn) =>
        btn.setButtonText(this.opts.useRemoteLabel).setCta().onClick(async () => {
          btn.setDisabled(true);
          await this.opts.onUseRemote();
          this.close();
        })
      );
  }

  onClose(): void {
    this.contentEl.empty();
  }
}

export interface PairingModalOptions {
  title: string;
  desc: string;
  pairingUri: string;
  code: string;
  expiresAt: string;
  copyLinkLabel: string;
  copiedNotice: string;
  closeLabel: string;
}

export class PairingModal extends Modal {
  constructor(app: App, private readonly opts: PairingModalOptions) {
    super(app);
  }

  onOpen(): void {
    const { contentEl } = this;
    contentEl.empty();
    contentEl.addClass("zk-sync-pairing-modal");
    contentEl.createEl("h2", { text: this.opts.title });
    contentEl.createEl("p", { text: this.opts.desc });
    contentEl.createEl("div", { cls: "zk-sync-pairing-expiry", text: `Expires: ${this.opts.expiresAt}` });

    const pre = contentEl.createEl("pre", { cls: "zk-sync-pairing-uri" });
    pre.setText(this.opts.pairingUri);

    new Setting(contentEl)
      .addButton((btn) =>
        btn.setButtonText(this.opts.copyLinkLabel).setCta().onClick(async () => {
          await navigator.clipboard.writeText(this.opts.pairingUri);
          new Notice(this.opts.copiedNotice);
        })
      )
      .addButton((btn) =>
        btn.setButtonText(this.opts.closeLabel).onClick(() => {
          this.close();
        })
      );
  }

  onClose(): void {
    this.contentEl.empty();
  }
}
