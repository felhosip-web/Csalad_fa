import assert from 'node:assert/strict';
import test from 'node:test';
import type { ParentChild, Person } from '../types/family';
import {
  computeFamilyTreeLayout,
  getPedigreeCollapseSet,
} from './treeLayout';

const makePerson = (id: string): Person => ({
  id,
  full_name: id,
  birth_name: '',
  gender: 'unknown',
  birth_date: '',
  death_date: '',
  is_living: true,
  avatar_path: '',
  notes: '',
  created_at: '',
  updated_at: '',
});

const makeRelation = (
  parent_id: string,
  child_id: string,
  relation_type: ParentChild['relation_type'] = 'biological',
): ParentChild => ({
  parent_id,
  child_id,
  union_id: null,
  relation_type,
  created_at: '',
});

test('marks shared biological ancestors and their converging paths', () => {
  const persons = ['ancestor', 'branch-a', 'branch-b', 'descendant', 'adoptive-parent'].map(
    makePerson,
  );
  const relations = [
    makeRelation('ancestor', 'branch-a'),
    makeRelation('ancestor', 'branch-b'),
    makeRelation('branch-a', 'descendant'),
    makeRelation('branch-b', 'descendant'),
    makeRelation('adoptive-parent', 'branch-a', 'adoptive'),
  ];
  const layout = computeFamilyTreeLayout(persons, [], relations);

  const collapse = getPedigreeCollapseSet('descendant', relations, layout);

  assert.equal(collapse.pathCounts.get('ancestor'), 2);
  assert.deepEqual(
    [...collapse.edgeIds].sort(),
    layout.childEdges
      .filter((edge) => edge.relationType === 'biological')
      .map((edge) => edge.id)
      .sort(),
  );
  assert.equal(collapse.personIds.has('adoptive-parent'), false);
  assert.equal(collapse.pathCounts.has('adoptive-parent'), false);
});
