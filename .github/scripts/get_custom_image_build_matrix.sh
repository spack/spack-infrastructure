#!/usr/bin/env bash

escapestr() { sed -e 's/[.\/]/\\&/g'; }

IMAGES_FILE=./.github/images.yml
MATRIX_FILE=matrix.json


if [[ -z $EVENT_TYPE ]]; then
    echo EVENT_TYPE env var must be set!
    exit 1
fi

# In the event of a force push, simply using ${{github.event.before}} won't work,
# since it refers to a commit that's no longer in our history. To work around this, we parse the commits manually and
if [ "$EVENT_TYPE" = "push" ]; then
    # Github sets this value as null on pull_request event types
    if [ -z "$COMMITS" ] || [ "$COMMITS" = "null" ]; then
        echo COMMITS env var must be set on push events
        exit 1
    fi

    FIRST_COMMIT=$(echo $COMMITS | jq -r '.[0].id')
    BEFORE_SHA=$FIRST_COMMIT~1
    AFTER_SHA=$(echo $COMMITS | jq -r '.[-1].id')
fi

# Defaults are for pull request events
GIT_DIFF="git diff ${BEFORE_SHA:-origin/main} ${AFTER_SHA:-HEAD}"

# A pull request never publishes an image, so it can build more than the images whose directory changed:
#   - every image, if the pull request changes how the images are built
#   - any image whose smoke test changed
# This isn't done on a push, as it would publish an image again, under the tag that it already has.
BUILD_ALL=0
BASE_IMAGES="[]"
if [ "$EVENT_TYPE" = "pull_request" ]; then
    if $GIT_DIFF --name-only | grep -qx \
        -e '\.github/workflows/custom_docker_builds\.yml' \
        -e '\.github/scripts/get_custom_image_build_matrix\.sh'; then
        BUILD_ALL=1
    fi

    # The images as they are on the base branch, to compare each smoke test against
    BASE_IMAGES=$(git show "origin/main:$IMAGES_FILE" | yq ".images" -o json)
fi

touch $MATRIX_FILE

# What gets fed into the $image var is defined at the end of the loop
while read -r image; do
    DOCKER_IMAGE_DIR=$(echo "$image" | jq -r '.path' | sed 's/^\.\///')
    DOCKER_IMAGE_DIR_PATTERN=$(echo $DOCKER_IMAGE_DIR | escapestr)

    export IMAGE_TAGS=$(echo "$image" | jq -r '.image')
    export IMAGE_PATH=$(echo "$image" | jq -r '.path')

    # Has the smoke test changed? (pull requests only, see above)
    TEST_MODIFIED=0
    if [ "$EVENT_TYPE" = "pull_request" ]; then
        IMAGE_TEST=$(echo "$image" | jq -r '.test // ""')
        BASE_IMAGE_TEST=$(echo "$BASE_IMAGES" | jq -r --arg path "$IMAGE_PATH" '.[] | select(.path == $path) | .test // ""')
        if [ "$IMAGE_TEST" != "$BASE_IMAGE_TEST" ]; then
            TEST_MODIFIED=1
        fi
    fi

    # Skip if neither the directory nor the smoke test was modified
    if [ "$BUILD_ALL" -eq 0 ] && [ "$TEST_MODIFIED" -eq 0 ] \
        && ! $GIT_DIFF --name-only | grep "^$DOCKER_IMAGE_DIR_PATTERN" > /dev/null; then
        continue
    fi

    # Only populate file with JSON if the value will not be empty.
    # We do this to make checking the result of this job easier.
    if [ ! -s $MATRIX_FILE ]; then
        echo '{"include": []}' > $MATRIX_FILE
    fi

    # Add to list of images to include in matrix. The smoke test is left out, as every value in the matrix
    # becomes part of the name of the job. The build job reads it from the images file instead.
    yq '.include += {"docker-image": env(IMAGE_PATH), "image-tags": env(IMAGE_TAGS)}' -o json -i $MATRIX_FILE -I 0

# This is where the input to the while loop variable $image comes in. This is called a "here string" and
# circumvents the issue with subshells setting global variables.
# https://www.gnu.org/savannah-checkouts/gnu/bash/manual/bash.html#Here-Strings
done <<< $(cat $IMAGES_FILE | yq ".images" -o json | jq -c ".[]")

# Now serialize out the images
cat $MATRIX_FILE
