// Identical management content can be reused across package releases.
// Version labels identify the builds, fingerprints identify the code.
export function releaseState({installed_release: installed, serving_release: serving, image, mode}) {
    const comparable = Boolean(installed?.fingerprint && serving?.fingerprint);
    if (comparable && installed.fingerprint !== serving.fingerprint) return 'pending';
    if (mode === 'docker' || image) {
        if (['partial', 'pending', 'updating', 'failed'].includes(image?.status)) return 'pending';
        if (!image?.applied_version || !image.version) return 'unknown';
        if (image.version !== image.applied_version) return 'pending';
        if (image.status !== 'current') return 'unknown';
    }
    return comparable ? 'matched' : 'unknown';
}
