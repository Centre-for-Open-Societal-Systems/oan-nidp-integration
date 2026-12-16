// One multibranch job, as oan-land-api-integration's and oan-pula-integration's. Every branch and pull request is
// tested and built.
//   develop (not a pull request): publish the image to ECR and deploy it to dev.
//   staging (not a pull request; a merge from develop): nothing is published; deploy to staging (QA) the image
//     develop published from the same source tree (ci/tree_image.py), so staging runs what dev ran.
// Both deploy the oan-helm chart charts/oan-nidp-integration as release oan-nidp-integration in namespace
// farmer-services, with oan-helm's environments/<dev|staging>/values/oan-nidp-integration.yaml read from
// OAN_HELM_REF (ci/deploy.sh). What has to exist first is in docs/CI_AND_DEPLOYMENT.md.

// The ECR registry of the account behind aws-ecr-creds (call inside withCredentials).
def ecrRegistry() {
    return sh(returnStdout: true, script: '''
      set +x
      account=$(aws sts get-caller-identity --query Account --output text)
      case "$account" in *[!0-9]*|'') exit 1 ;; esac
      test "${#account}" = 12
      printf '%s.dkr.ecr.%s.amazonaws.com' "$account" "$AWS_REGION"
    ''').trim()
}

pipeline {
    agent any
    options {
        disableConcurrentBuilds()
        timestamps()
        timeout(time: 40, unit: 'MINUTES')
    }
    environment {
        AWS_REGION = 'ap-south-1'
        ECR_REPOSITORY = 'eoan/nidp-integration/farmer-profile-dedup'
        HELM_RELEASE = 'oan-nidp-integration'
        HELM_NAMESPACE = 'farmer-services'
        // The secret the chart reads its credentials from; CI only ever creates a starter one.
        APP_SECRET = 'oan-nidp-integration'
        // The chart and the environments' values live in oan-helm (public), not in this repository.
        OAN_HELM_REPO = 'https://github.com/Centre-for-Open-Societal-Systems/oan-helm.git'
        OAN_HELM_REF = 'main'
        HELM_CHART = 'charts/oan-nidp-integration'
        // The Dockerfile's pip cache mount needs BuildKit.
        DOCKER_BUILDKIT = '1'
    }
    stages {
        stage('Test') {
            steps {
                checkout scm
                script {
                    def version = sh(returnStdout: true,
                        script: '''sed -n 's/^version = "\\(.*\\)"$/\\1/p' pyproject.toml | head -n 1''').trim()
                    if (!(version ==~ /[0-9]+\.[0-9]+\.[0-9]+.*/)) {
                        error("Could not read the version from pyproject.toml: '${version}'")
                    }
                    def branch = (env.BRANCH_NAME ?: 'local').replaceAll('[^A-Za-z0-9.-]', '-').toLowerCase()
                    // Tags are immutable in ECR: the build number makes each one new.
                    env.IMAGE_TAG = "${version}-${branch}.${env.BUILD_NUMBER}"
                    env.SOURCE_COMMIT = sh(returnStdout: true, script: 'git rev-parse --verify HEAD').trim()
                }
                sh '''
                    set -eu
                    # .dockerignore keeps tests/ out of the service image, so the test image gets its own
                    # context: exactly these files, piped in.
                    tar -cf - requirements.lock.txt src tests ci/test.Dockerfile |
                      docker build -f ci/test.Dockerfile -t "oan-ci/nidp-tests:$IMAGE_TAG" -
                    docker run --rm "oan-ci/nidp-tests:$IMAGE_TAG"
                '''
            }
        }
        stage('Build') {
            steps {
                sh '''
                    set -eu
                    docker build --label "org.opencontainers.image.revision=$SOURCE_COMMIT" \
                      -t "oan-ci/farmer-profile-dedup:$IMAGE_TAG" .
                    # The app, its CLI and the Gen 2 worker load in the image, offline and without settings.
                    docker run --rm --network none --entrypoint python "oan-ci/farmer-profile-dedup:$IMAGE_TAG" \
                      -c "import openg2p_farmer_profile_dedup.main, openg2p_farmer_profile_dedup.app, openg2p_farmer_profile_dedup.gen2.worker"
                '''
            }
        }
        stage('Publish') {
            when { allOf { branch 'develop'; not { changeRequest() } } }
            steps {
                withCredentials([[$class: 'AmazonWebServicesCredentialsBinding', credentialsId: 'aws-ecr-creds']]) {
                    script { env.ECR_REGISTRY = ecrRegistry() }
                    sh '''
                        set -eu
                        set +x
                        export DOCKER_CONFIG
                        DOCKER_CONFIG=$(mktemp -d)
                        trap 'rm -rf "$DOCKER_CONFIG"' EXIT
                        aws ecr get-login-password --region "$AWS_REGION" |
                          docker login --username AWS --password-stdin "$ECR_REGISTRY"
                        python3 ci/ecr_repository.py ensure "$ECR_REPOSITORY"
                        image="$ECR_REGISTRY/$ECR_REPOSITORY:$IMAGE_TAG"
                        docker tag "oan-ci/farmer-profile-dedup:$IMAGE_TAG" "$image"
                        docker push "$image"
                        digest=$(aws ecr describe-images --region "$AWS_REGION" --repository-name "$ECR_REPOSITORY" \
                          --image-ids "imageTag=$IMAGE_TAG" --query 'imageDetails[0].imageDigest' --output text)
                        echo "published $image ($digest)"
                        printf '%s' "$digest" > .image-digest
                        docker rmi "$image" >/dev/null || true
                        # The source tree's tag, by which a merge into staging finds this image.
                        python3 ci/tree_image.py tag "$IMAGE_TAG"
                    '''
                    script {
                        // The deploy (another agent) pins the image by this digest, as oan-helm does.
                        env.IMAGE_DIGEST = readFile('.image-digest').trim()
                        if (!(env.IMAGE_DIGEST ==~ /sha256:[0-9a-f]{64}/)) {
                            error("Could not read the published image's digest: '${env.IMAGE_DIGEST}'")
                        }
                    }
                }
            }
        }
        stage('Find the develop image') {
            when { allOf { branch 'staging'; not { changeRequest() } } }
            steps {
                withCredentials([[$class: 'AmazonWebServicesCredentialsBinding', credentialsId: 'aws-ecr-creds']]) {
                    script {
                        env.ECR_REGISTRY = ecrRegistry()
                        // Fails when develop never built this source tree.
                        def found = sh(returnStdout: true, script: 'python3 ci/tree_image.py find').trim().tokenize(' ')
                        if (found.size() != 2 || !(found[1] ==~ /sha256:[0-9a-f]{64}/)) {
                            error("Unexpected answer from ci/tree_image.py find: '${found.join(' ')}'")
                        }
                        // Kept apart from IMAGE_TAG, which names this build's local images (cleaned up in post).
                        env.STAGING_IMAGE_TAG = found[0]
                        env.STAGING_IMAGE_DIGEST = found[1]
                        echo "staging deploys ${env.ECR_REPOSITORY}:${found[0]} (${found[1]}), develop's build of this tree"
                    }
                }
            }
        }
        stage('Deploy (dev)') {
            when {
                beforeAgent true
                allOf { branch 'develop'; not { changeRequest() } }
            }
            agent { label 'oan-ci-deploy' }
            options { timeout(time: 15, unit: 'MINUTES') }
            steps {
                checkout scm
                withCredentials([file(credentialsId: 'farmer-dev-kubeconfig', variable: 'KUBECONFIG')]) {
                    sh 'bash ci/deploy.sh dev'
                }
            }
        }
        stage('Deploy (staging)') {
            when {
                beforeAgent true
                allOf { branch 'staging'; not { changeRequest() } }
            }
            agent { label 'oan-ci-deploy' }
            options { timeout(time: 15, unit: 'MINUTES') }
            steps {
                checkout scm
                withCredentials([file(credentialsId: 'staging-farmer-kubeconfig', variable: 'KUBECONFIG')]) {
                    withEnv(["IMAGE_TAG=${env.STAGING_IMAGE_TAG}", "IMAGE_DIGEST=${env.STAGING_IMAGE_DIGEST}"]) {
                        sh 'bash ci/deploy.sh staging'
                    }
                }
            }
        }
    }
    post {
        always {
            sh '''
                docker rmi "oan-ci/nidp-tests:$IMAGE_TAG" "oan-ci/farmer-profile-dedup:$IMAGE_TAG" >/dev/null 2>&1 || true
            '''
        }
    }
}
