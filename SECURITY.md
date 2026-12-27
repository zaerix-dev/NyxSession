# Security Policy

## Transparency & Data Handling
- **Zero External Exfiltration**: `NyxSession` never forwards session strings, auth keys, or user metadata to third-party servers.
- **Local Persistence Only**: Loaded workspaces are stored strictly in your own local SQLite database (`nyx_data.db`), which is excluded from Git via `.gitignore`.
- **Self-Service Wipe**: Users can erase their stored workspace anytime via **Terminate Bot → Clear Saved Workspace**.

## Reporting a Vulnerability
If you discover a security bug or issue, please open a private security advisory or contact `@zaerix-dev` on GitHub instead of posting live credentials publicly.
