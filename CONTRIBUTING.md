# Contributing to ˹Nʏx ҳ Sᴇꜱꜱɪᴏɴ˼

Contributions, bug reports, and feature ideas are welcome.

## Development Workflow
1. Fork the repository and create a clean feature branch.
2. Make your changes with clear, modular Python code.
3. Run the test suite before opening a PR:
   ```bash
   python3 -m compileall -q bot.py config.py core utils tests
   python3 -m unittest discover -s tests -v
   ```
4. Never commit `.env`, `*.session`, or `*.db` files.
