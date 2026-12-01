/** @type {import("eslint").Linter.Config} */
module.exports = {
  extends: [require.resolve('@shared/eslint/node.js')],
  env: { es6: true },
  parserOptions: {
    project: 'tsconfig.json',
    tsconfigRootDir: __dirname,
    sourceType: 'module',
  },
  ignorePatterns: ['**/*.test.ts', '**/*.spec.ts'],
  rules: {
    'no-restricted-imports': ['error', {
      patterns: [{
        group: ['supertokens-node/lib/*'],
        message: 'Prefer a public supertokens-node entry point. Native ESM binds default imports of these CJS files to module.exports; wrap them with cjsDefaultExport and disable this rule with a reason.',
      }],
    }],
  },
};
