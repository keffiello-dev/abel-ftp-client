import sys

if __name__ == '__main__':
    if '--ci-smoke-test' in sys.argv:
        from ci_smoke import main
    else:
        from abel_ftp.__main__ import main
    raise SystemExit(main())
