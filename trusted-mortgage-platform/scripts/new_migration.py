"""Write a migration for model changes:  python -m scripts.new_migration "add servicer phone"

Check the generated file before committing: a renamed column appears as a drop and an add
(change it to op.alter_column / batch_op.alter_column so the data is kept), and any data
that has to move between columns must be written by hand.
"""
import sys

from tmap.kernel import migrate

if __name__ == "__main__":
    if len(sys.argv) != 2 or not sys.argv[1].strip():
        sys.exit(__doc__)
    print(migrate.new_revision(sys.argv[1].strip()))
