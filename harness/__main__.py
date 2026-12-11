import sys

if len(sys.argv) >= 2 and sys.argv[1] == "desktop-worker":
    from .desktop_worker import main as _dw_main
    _dw_main(sys.argv[2:])
else:
    from .cli import main
    main()
